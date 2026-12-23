"""DynamoDB tables collector (v2 blind-spot coverage). Cost usage-based -> $0."""

from collectors.base import BaseCollector


class DynamoDBCollector(BaseCollector):
    RESOURCE_TYPE = "dynamodb"

    def collect(self) -> list:
        client = self._make_client("dynamodb")
        resources = []
        self.logger.info("Collecting DynamoDB tables")
        try:
            paginator = client.get_paginator("list_tables")
            for page in paginator.paginate():
                for name in page.get("TableNames", []):
                    desc = client.describe_table(TableName=name).get("Table", {})
                    arn = desc.get("TableArn", "")
                    tags = {}
                    if arn:
                        try:
                            tags = self._extract_tags(client.list_tags_of_resource(ResourceArn=arn).get("Tags", []))
                        except Exception:
                            pass
                    resources.append({
                        "resource_id": arn or name,
                        "resource_type": self.RESOURCE_TYPE,
                        "resource_name": name,
                        "account_id": self.account_id,
                        "region": self.region,
                        "state": desc.get("TableStatus", "Unknown"),
                        "created_at": desc.get("CreationDateTime"),
                        "tags": tags,
                        "estimated_cost_usd": 0,
                        "raw_api_response": {k: desc.get(k) for k in ("TableName", "TableStatus", "BillingModeSummary", "TableSizeBytes", "ItemCount")},
                    })
        except Exception as e:
            self.logger.error(f"DynamoDB collection failed: {e}")
            raise
        self.logger.info(f"Collected {len(resources)} DynamoDB table(s)")
        return resources
