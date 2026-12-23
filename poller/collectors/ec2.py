"""
EC2 instances collector.

Collects all EC2 instances in the configured region.
Skips 'terminated' and 'shutting-down' instances — they no longer exist
and billing has stopped. Running and stopped instances are both tracked.

Running instances are also probed for ~14 days of near-zero CPU via
CloudWatch and tagged _idle_14d for the ec2_idle_14d alert rule.
"""

import os
from datetime import UTC, datetime, timedelta

from utils.cost import estimate_ec2_cost

from collectors.base import BaseCollector


class EC2Collector(BaseCollector):

    RESOURCE_TYPE = "ec2"

    _SKIP_STATES = {"terminated", "shutting-down"}

    def collect(self) -> list:
        """
        Collect all non-terminated EC2 instances.
        AWS returns instances grouped in Reservations — we flatten this
        into a single list of resource dicts.
        """
        client = self._make_client("ec2")
        cloudwatch = self._make_client("cloudwatch")
        resources = []

        self.logger.info("Collecting EC2 instances")

        try:
            for page in self._describe_pages(client):
                for reservation in page.get("Reservations", []):
                    for instance in reservation.get("Instances", []):

                        state = instance.get("State", {}).get("Name", "unknown")

                        if state in self._SKIP_STATES:
                            continue

                        resource_id = instance["InstanceId"]
                        tags_raw = instance.get("Tags", [])
                        tags = self._extract_tags(tags_raw)
                        name = self._extract_name(tags_raw, resource_id)
                        instance_type = instance.get("InstanceType", "unknown")
                        launch_time = instance.get("LaunchTime")
                        cost = estimate_ec2_cost(instance_type, launch_time, state=state)

                        # Idle detection: ~14 days of near-zero CPU on running
                        # instances. Stopped instances have no CloudWatch
                        # metrics so the tag is simply omitted. A CloudWatch
                        # failure never crashes the collector.
                        if state == "running":
                            self._tag_idle_status(cloudwatch, resource_id, tags)

                        resources.append(
                            {
                                "resource_id": resource_id,
                                "resource_type": self.RESOURCE_TYPE,
                                "resource_name": name,
                                "account_id": self.account_id,
                                "region": self.region,
                                "state": state,
                                "created_at": launch_time,
                                "tags": tags,
                                "estimated_cost_usd": cost,
                                "raw_api_response": instance,
                            }
                        )

        except Exception as e:
            self.logger.error(f"EC2 collection failed: {e}")
            raise

        self.logger.info(f"Collected {len(resources)} EC2 instance(s)")
        return resources

    def _describe_pages(self, client):
        """Yield describe_instances pages. When RE_DISCOVERY_ENABLED=true,
        discover instance IDs via Resource Explorer search first, then
        describe only those instances; ANY failure (service unsupported,
        empty index, throttling) falls back to the full paginated describe."""
        if os.environ.get("RE_DISCOVERY_ENABLED", "").lower() in ("1", "true", "yes"):
            try:
                ids = self._re_discovery_ids()
                if ids:
                    self.logger.info(f"RE discovery: {len(ids)} EC2 instance(s) indexed")
                    for i in range(0, len(ids), 100):
                        yield client.describe_instances(InstanceIds=ids[i:i + 100])
                    return
                self.logger.warning("RE discovery returned no instances — falling back to describe_instances")
            except Exception as e:
                self.logger.warning(f"RE discovery failed ({type(e).__name__}: {e}) — falling back to describe_instances")
        paginator = client.get_paginator("describe_instances")
        yield from paginator.paginate()

    def _re_discovery_ids(self) -> list:
        client = self._make_client("resource-explorer-2")
        query = f"resourcetype:AWS::EC2::Instance region:{self.region}"
        ids, token = [], None
        while True:
            kwargs = {"QueryString": query, "MaxResults": 1000}
            if token:
                kwargs["NextToken"] = token
            resp = client.search(**kwargs)
            for item in resp.get("Resources", []):
                arn = item.get("Arn", "")
                if "instance/" in arn:
                    ids.append(arn.rsplit("instance/", 1)[-1])
            token = resp.get("NextToken")
            if not token:
                break
        return ids

    def _tag_idle_status(self, cloudwatch, instance_id: str, tags: dict) -> None:
        """
        Tag the instance with _idle_14d based on the last 14 days of
        CPUUtilization. Idle = max Average < 2.0 AND max Maximum < 10.0.

        Sets tags["_idle_14d"] = "true"/"false". Omits the tag (and never
        raises) if CloudWatch is unavailable or returns no datapoints.
        """
        try:
            end_time = datetime.now(UTC)
            start_time = end_time - timedelta(days=14)
            response = cloudwatch.get_metric_statistics(
                Namespace="AWS/EC2",
                MetricName="CPUUtilization",
                Dimensions=[{"Name": "InstanceId", "Value": instance_id}],
                StartTime=start_time,
                EndTime=end_time,
                Period=3600,
                Statistics=["Average", "Maximum"],
            )
            datapoints = response.get("Datapoints", [])
            if datapoints:
                max_average = max(dp.get("Average") or 0.0 for dp in datapoints)
                max_maximum = max(dp.get("Maximum") or 0.0 for dp in datapoints)
                idle = max_average < 2.0 and max_maximum < 10.0
            else:
                idle = False
            tags["_idle_14d"] = "true" if idle else "false"
        except Exception as e:
            self.logger.warning(
                f"Idle check failed for EC2 instance {instance_id}: {e}"
            )
            # Tag omitted — the ec2_idle_14d rule simply won't match.
