"""
S3 buckets collector.

S3 is a global service — list_buckets returns all buckets
regardless of region. We call get_bucket_location per bucket
to store the actual region each bucket lives in.

get_bucket_tagging raises NoSuchTagSet when a bucket has no tags.
This is expected — we catch it specifically and return empty tags.

Cost estimation not available in v1 — requires Storage Lens or
CloudWatch metrics. Displayed as N/A in dashboard.
"""

import json

from collectors.base import BaseCollector


class S3Collector(BaseCollector):

    RESOURCE_TYPE = "s3"

    def collect(self) -> list:
        # S3 is global — no region needed for list_buckets
        client = self._make_client("s3")
        resources = []

        self.logger.info("Collecting S3 buckets")

        try:
            response = client.list_buckets()

            for bucket in response.get("Buckets", []):
                name = bucket["Name"]
                create_time = bucket.get("CreationDate")

                # Get actual bucket region
                bucket_region = self._get_bucket_region(client, name)

                # Get tags — NoSuchTagSet is expected for untagged buckets
                tags = self._get_bucket_tags(client, name)
                is_public = self._is_public(client, name)
                if not is_public:
                    # ACL-private can still be public via bucket policy
                    pol = self._is_public_policy(client, name)
                    if pol:
                        is_public = pol
                encrypted = self._is_encrypted(client, name)
                versioning = self._bucket_versioning(client, name)
                if versioning:
                    tags["_versioning"] = versioning

                resources.append(
                    {
                        "resource_id": name,
                        "resource_type": self.RESOURCE_TYPE,
                        "resource_name": name,
                        "account_id": self.account_id,
                        "region": bucket_region,
                        "state": "active",
                        "created_at": create_time,
                        "tags": tags,
                        "estimated_cost_usd": 0,
                        "is_public": is_public,
                        "encrypted": encrypted,
                        "raw_api_response": bucket,
                    }
                )

        except Exception as e:
            self.logger.error(f"S3 collection failed: {e}")
            raise

        self.logger.info(f"Collected {len(resources)} S3 bucket(s)")
        return resources

    def _get_bucket_region(self, client, bucket_name: str) -> str:
        """
        Get the region a bucket lives in.
        Returns None for us-east-1 — AWS returns None for the default region.
        We normalise this to 'us-east-1' explicitly.
        """
        try:
            response = client.get_bucket_location(Bucket=bucket_name)
            location = response.get("LocationConstraint")
            # AWS returns None for us-east-1 (legacy behaviour)
            return location if location else "us-east-1"
        except Exception as e:
            self.logger.warning(f"Could not get region for bucket {bucket_name}: {e}")
            return "unknown"

    def _get_bucket_tags(self, client, bucket_name: str) -> dict:
        """
        Get bucket tags. NoSuchTagSet is expected when a bucket has no tags
        and is not an error — return empty dict silently.
        """
        try:
            response = client.get_bucket_tagging(Bucket=bucket_name)
            return self._extract_tags(response.get("TagSet", []))
        except client.exceptions.ClientError as e:
            error_code = e.response["Error"]["Code"]
            if error_code == "NoSuchTagSet":
                # Expected — bucket has no tags
                return {}
            self.logger.warning(f"Could not get tags for bucket {bucket_name}: {e}")
            return {}
        except Exception as e:
            self.logger.warning(f"Could not get tags for bucket {bucket_name}: {e}")
            return {}

    def _is_public(self, client, bucket_name: str):
        """1 if ACL grants AllUsers/AuthenticatedUsers, 0 if private, None if unknown."""
        try:
            acl = client.get_bucket_acl(Bucket=bucket_name)
            for grant in acl.get("Grants", []):
                uri = grant.get("Grantee", {}).get("URI", "")
                if uri.endswith("AllUsers") or uri.endswith("AuthenticatedUsers"):
                    return 1
            return 0
        except Exception as e:
            self.logger.warning(f"Could not get ACL for bucket {bucket_name}: {e}")
            return None

    def _is_encrypted(self, client, bucket_name: str):
        """1 if default encryption configured, 0 if explicitly none, None if unknown."""
        try:
            client.get_bucket_encryption(Bucket=bucket_name)
            return 1
        except Exception as e:
            code = ""
            try:
                code = e.response["Error"]["Code"]
            except Exception:
                code = str(e)
            if "ServerSideEncryptionConfigurationNotFoundError" in code:
                return 0
            self.logger.warning(f"Could not get encryption for bucket {bucket_name}: {e}")
            return None

    def _bucket_versioning(self, client, bucket_name: str):
        try:
            status = client.get_bucket_versioning(Bucket=bucket_name).get("Status")
            return status or "Unenabled"
        except Exception:
            return None

    def _is_public_policy(self, client, bucket_name: str):
        """1 if bucket policy grants public principals, 0 if policy exists but private, None if none/unknown."""
        try:
            policy_raw = client.get_bucket_policy(Bucket=bucket_name).get("Policy", "")
            policy = json.loads(policy_raw or "{}")
        except Exception:
            return None  # NoSuchBucketPolicy is the common case
        for stmt in policy.get("Statement", []) or []:
            if stmt.get("Effect") != "Allow":
                continue
            principal = stmt.get("Principal")
            principals = principal if isinstance(principal, list) else [principal]
            for princ in principals:
                if princ in ("*", {"AWS": "*"}, {"AWS": ["*"]}):
                    return 1
                if isinstance(princ, dict):
                    aws_princ = princ.get("AWS")
                    aws_list = aws_princ if isinstance(aws_princ, list) else [aws_princ]
                    if "*" in aws_list or "*" in aws_princ if isinstance(aws_princ, str) else False:
                        return 1
                    if isinstance(aws_princ, str) and aws_princ == "*":
                        return 1
        return 0
