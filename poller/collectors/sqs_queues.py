"""SQS queues collector (v2 blind-spot coverage). Cost usage-based -> $0."""

from datetime import UTC, datetime

from collectors.base import BaseCollector


class SQSCollector(BaseCollector):
    RESOURCE_TYPE = "sqs"

    def collect(self) -> list:
        client = self._make_client("sqs")
        resources = []
        self.logger.info("Collecting SQS queues")
        try:
            paginator = client.get_paginator("list_queues")
            for page in paginator.paginate():
                for url in page.get("QueueUrls", []):
                    attrs = client.get_queue_attributes(
                        QueueUrl=url, AttributeNames=["CreatedTimestamp", "QueueArn"]
                    ).get("Attributes", {})
                    arn = attrs.get("QueueArn", url)
                    name = url.rsplit("/", 1)[-1]
                    tags = {}
                    try:
                        tags = self._extract_tags([{"Key": k, "Value": v} for k, v in client.list_queue_tags(QueueUrl=url).get("Tags", {}).items()])
                    except Exception:
                        pass
                    created = None
                    if attrs.get("CreatedTimestamp"):
                        try:
                            created = datetime.fromtimestamp(int(attrs["CreatedTimestamp"]), tz=UTC)
                        except Exception:
                            created = None
                    resources.append({
                        "resource_id": arn,
                        "resource_type": self.RESOURCE_TYPE,
                        "resource_name": name,
                        "account_id": self.account_id,
                        "region": self.region,
                        "state": "active",
                        "created_at": created,
                        "tags": tags,
                        "estimated_cost_usd": 0,
                        "raw_api_response": {"QueueUrl": url, "CreatedTimestamp": attrs.get("CreatedTimestamp")},
                    })
        except Exception as e:
            self.logger.error(f"SQS collection failed: {e}")
            raise
        self.logger.info(f"Collected {len(resources)} SQS queue(s)")
        return resources
