"""Lambda functions collector (v2 blind-spot coverage).

Cost: usage-based (requests + GB-seconds) — not modelled; shown as $0 run-rate.
"""

from collectors.base import BaseCollector


class LambdaCollector(BaseCollector):
    RESOURCE_TYPE = "lambda"

    def collect(self) -> list:
        client = self._make_client("lambda")
        resources = []
        self.logger.info("Collecting Lambda functions")
        try:
            paginator = client.get_paginator("list_functions")
            for page in paginator.paginate():
                for fn in page.get("Functions", []):
                    arn = fn.get("FunctionArn", "")
                    tags = {}
                    if arn:
                        try:
                            tags = self._extract_tags(
                                [{"Key": k, "Value": v} for k, v in client.list_tags(Resource=arn).get("Tags", {}).items()]
                            )
                        except Exception:
                            pass
                    resources.append({
                        "resource_id": arn or fn.get("FunctionName", ""),
                        "resource_type": self.RESOURCE_TYPE,
                        "resource_name": fn.get("FunctionName"),
                        "account_id": self.account_id,
                        "region": self.region,
                        "state": fn.get("State") or "Unknown",
                        "created_at": fn.get("LastModified"),
                        "tags": tags,
                        "estimated_cost_usd": 0,
                        "raw_api_response": {k: fn.get(k) for k in ("FunctionName", "Runtime", "State", "LastModified", "MemorySize", "Timeout")},
                    })
        except Exception as e:
            self.logger.error(f"Lambda collection failed: {e}")
            raise
        self.logger.info(f"Collected {len(resources)} Lambda function(s)")
        return resources
