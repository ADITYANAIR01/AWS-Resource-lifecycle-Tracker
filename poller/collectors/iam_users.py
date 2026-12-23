"""
IAM users collector.

Collects all IAM users in the account.
IAM is a global service — region is stored as 'global'.

For each user we track:
  - Creation date
  - Last activity (most recent of: console login, access key last used)
  - Active access keys count
  - Tags

We do NOT collect or store:
  - Passwords
  - Secret access keys
  - Policy details
  - Permission boundaries

last_modified is set to the most recent activity timestamp.
State: 'active' if activity within threshold, 'inactive' if not.
The actual alerting threshold is evaluated in Phase 5 alert engine —
here we just store the raw last-activity date.
"""

from datetime import UTC, datetime

from collectors.base import BaseCollector


class IAMUserCollector(BaseCollector):

    RESOURCE_TYPE = "iam_user"

    def collect(self) -> list:
        # IAM is global — region stored as 'global'
        client = self._make_client("iam")
        resources = []

        self.logger.info("Collecting IAM users")

        try:
            paginator = client.get_paginator("list_users")

            for page in paginator.paginate():
                for user in page.get("Users", []):

                    username = user["UserName"]
                    create_time = user.get("CreateDate")
                    user_arn = user.get("Arn", "")

                    # Get tags for this user
                    tags = self._fetch_user_tags(client, username)

                    # MFA finding: users with a console password should have
                    # MFA. Record _mfa_enabled on the tag set ("true"/"false"
                    # when a console password exists, "n/a" without one); the
                    # tag is omitted if the check fails — never crashes the
                    # collector.
                    mfa_status = self._mfa_status(client, username)
                    if mfa_status is not None:
                        tags["_mfa_enabled"] = mfa_status

                    # Get last activity across all access keys
                    last_activity, key_age_days = self._get_last_activity(client, username, user)

                    # State based on whether we found any activity timestamp
                    state = "active" if last_activity else "inactive"

                    resources.append(
                        {
                            "resource_id": user_arn or username,
                            "resource_type": self.RESOURCE_TYPE,
                            "resource_name": username,
                            "account_id": self.account_id,
                            "region": "global",
                            "state": state,
                            "created_at": create_time,
                            # Real activity clock (console login / access-key
                            # last used). Persisted to resources.last_activity_at
                            # by insert_or_update_resource; the iam_user_inactive
                            # rule measures this column, NOT last_modified.
                            "last_activity_at": last_activity,
                            "key_age_days": key_age_days,
                            "tags": tags,
                            "estimated_cost_usd": 0,
                            "raw_api_response": {
                                **user,
                                "last_activity": (
                                    last_activity.isoformat() if last_activity else None
                                ),
                            },
                        }
                    )

        except Exception as e:
            self.logger.error(f"IAM user collection failed: {e}")
            raise

        self.logger.info(f"Collected {len(resources)} IAM user(s)")
        return resources

    def _get_last_activity(self, client, username: str, user: dict):
        """
        Find the most recent activity timestamp for a user.
        Checks: console password last used + each access key last used.
        Returns (most recent datetime or None, max access-key age days or None).
        """
        timestamps = []
        key_ages = []
        _now = datetime.now(UTC)

        # Console last login
        password_last_used = user.get("PasswordLastUsed")
        if password_last_used:
            timestamps.append(password_last_used)

        # Access key last used
        try:
            keys_response = client.list_access_keys(UserName=username)
            for key in keys_response.get("AccessKeyMetadata", []):
                created = key.get("CreateDate")
                if created is not None:
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=UTC)
                    key_ages.append((_now - created).days)
                key_id = key.get("AccessKeyId")
                if not key_id:
                    continue
                try:
                    used_response = client.get_access_key_last_used(AccessKeyId=key_id)
                    last_used = used_response.get("AccessKeyLastUsed", {}).get(
                        "LastUsedDate"
                    )
                    if last_used:
                        timestamps.append(last_used)
                except Exception:
                    # If we can't get last used for a key, skip it
                    pass
        except Exception as e:
            self.logger.warning(f"Could not fetch access keys for user {username}: {e}")

        max_key_age = max(key_ages) if key_ages else None
        if not timestamps:
            return None, max_key_age

        # Normalise all timestamps to UTC-aware
        aware = []
        for ts in timestamps:
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            aware.append(ts)

        return max(aware), max_key_age

    def _fetch_user_tags(self, client, username: str) -> dict:
        """Fetch tags for an IAM user. Returns {} on failure."""
        try:
            response = client.list_user_tags(UserName=username)
            return self._extract_tags(response.get("Tags", []))
        except Exception as e:
            self.logger.warning(f"Could not fetch tags for IAM user {username}: {e}")
            return {}

    def _mfa_status(self, client, username: str):
        """
        Determine MFA status for an IAM user.

        Returns "true" if the user has a console password and at least one
        MFA device, "false" if they have a console password but no MFA
        devices, "n/a" if they have no console login profile, or None if the
        check failed (the caller omits the tag).
        """
        try:
            try:
                client.get_login_profile(UserName=username)
            except client.exceptions.NoSuchEntityException:
                # No console password — MFA is not applicable.
                return "n/a"
            # Has a console password — check for registered MFA devices.
            devices = client.list_mfa_devices(UserName=username).get("MFADevices", [])
            return "true" if devices else "false"
        except Exception as e:
            self.logger.warning(f"MFA check failed for IAM user {username}: {e}")
            return None
