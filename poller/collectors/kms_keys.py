"""KMS keys collector (v2 blind-spot coverage). Run-rate: $1/key/month."""

from decimal import Decimal

from collectors.base import BaseCollector

KMS_KEY_MONTHLY_RATE = Decimal("1.00")


class KMSCollector(BaseCollector):
    RESOURCE_TYPE = "kms"

    def collect(self) -> list:
        client = self._make_client("kms")
        resources = []
        self.logger.info("Collecting KMS keys")
        try:
            paginator = client.get_paginator("list_keys")
            for page in paginator.paginate():
                for entry in page.get("Keys", []):
                    key_id = entry["KeyId"]
                    meta = client.describe_key(KeyId=key_id).get("KeyMetadata", {})
                    # Skip AWS-managed keys (aws/* aliases generate these en masse)
                    arn = meta.get("Arn", "")
                    description = meta.get("Description", "")
                    if meta.get("KeyManager") == "AWS":
                        continue
                    tags = {}
                    try:
                        tags = self._extract_tags(client.list_resource_tags(KeyId=key_id).get("Tags", []))
                    except Exception:
                        pass
                    resources.append({
                        "resource_id": arn or key_id,
                        "resource_type": self.RESOURCE_TYPE,
                        "resource_name": tags.get("Name") or description or key_id,
                        "account_id": self.account_id,
                        "region": self.region,
                        "state": meta.get("KeyState", "Unknown"),
                        "created_at": meta.get("CreationDate"),
                        "tags": tags,
                        "estimated_cost_usd": KMS_KEY_MONTHLY_RATE,
                        "raw_api_response": {"KeyId": key_id, "KeyState": meta.get("KeyState"), "KeyManager": meta.get("KeyManager"), "Enabled": meta.get("Enabled")},
                    })
        except Exception as e:
            self.logger.error(f"KMS collection failed: {e}")
            raise
        self.logger.info(f"Collected {len(resources)} KMS key(s)")
        return resources
