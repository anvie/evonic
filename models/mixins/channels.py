import sqlite3
import json
import uuid
import random
import string
from typing import Dict, Any, List, Optional


def whatsapp_group_agent_ids(channel_type, owner, config):
    """Only explicit shared routes can receive groups. Exclude known DM routes."""
    if channel_type == 'whatsapp':
        return {owner} if owner else set()
    if channel_type != 'whatsapp_shared' or not isinstance(config, dict):
        return set()
    routes = config.get('routes')
    if not isinstance(routes, dict):
        return set()
    # Manually entered routes may have no learned JID until the first message.
    learned = config.get('jid_routes')
    agents = set()
    for key, agent_id in routes.items():
        route = learned.get(key) if isinstance(learned, dict) else None
        jid = route.get('primary') if isinstance(route, dict) else None
        if isinstance(jid, str) and jid and not jid.endswith('@g.us'):
            continue
        if isinstance(agent_id, str) and agent_id:
            agents.add(agent_id)
    return agents


class ChannelMixin:
    """Channel CRUD operations. Requires self._connect() from the host class."""

    def get_channels(self, agent_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT id, agent_id, type, name, config, enabled, created_at, updated_at FROM channels WHERE agent_id = ? ORDER BY name LIMIT 100", (agent_id,))
            results = []
            for row in cursor.fetchall():
                d = dict(row)
                if d.get('config'):
                    try:
                        d['config'] = json.loads(d['config'])
                    except (json.JSONDecodeError, TypeError):
                        pass
                results.append(d)
            return results

    def get_channel(self, channel_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT id, agent_id, type, name, config, enabled, created_at, updated_at FROM channels WHERE id = ?", (channel_id,))
            row = cursor.fetchone()
            if not row:
                return None
            d = dict(row)
            if d.get('config'):
                try:
                    d['config'] = json.loads(d['config'])
                except (json.JSONDecodeError, TypeError):
                    pass
            return d

    def get_shared_channels(self) -> List[Dict[str, Any]]:
        """Channels not bound to any agent (agent_id IS NULL) — shared
        channels managed centrally in System Settings."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, agent_id, type, name, config, enabled, created_at, updated_at "
                "FROM channels WHERE agent_id IS NULL ORDER BY name LIMIT 100")
            results = []
            for row in cursor.fetchall():
                d = dict(row)
                if d.get('config'):
                    try:
                        d['config'] = json.loads(d['config'])
                    except (json.JSONDecodeError, TypeError):
                        pass
                results.append(d)
            return results

    def create_channel(self, channel: Dict[str, Any]) -> str:
        agent_id = channel.get('agent_id')  # None for shared channels
        name = channel.get('name', '')
        chan_id = channel.get('id') or str(uuid.uuid4())
        cfg = channel.get('config', {})
        if isinstance(cfg, dict):
            cfg.setdefault('mode', 'restricted')
            cfg = json.dumps(cfg)
        with self._connect() as conn:
            cursor = conn.cursor()
            # Guard: no duplicate channel name within the same agent
            # (IS is NULL-safe equality — covers agentless shared channels)
            cursor.execute(
                "SELECT id FROM channels WHERE agent_id IS ? AND name = ?",
                (agent_id, name)
            )
            if cursor.fetchone():
                raise ValueError(
                    f"Channel '{name}' already exists for agent '{agent_id}'"
                )
            cursor.execute("""
                INSERT INTO channels (id, agent_id, type, name, config, enabled)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                chan_id, agent_id, channel['type'],
                name, cfg, channel.get('enabled', True)
            ))
            conn.commit()
        return chan_id

    def update_channel(self, channel_id: str, data: Dict[str, Any]) -> bool:
        allowed = {'name', 'type', 'config', 'enabled'}
        updates = {k: v for k, v in data.items() if k in allowed}
        if 'config' in updates and isinstance(updates['config'], dict):
            updates['config'] = json.dumps(updates['config'])
        if not updates:
            return False
        with self._connect() as conn:
            cursor = conn.cursor()
            # Guard: renaming to a name that already exists for this agent
            if 'name' in updates:
                # Get the agent_id for this channel
                cursor.execute("SELECT agent_id FROM channels WHERE id = ?", (channel_id,))
                row = cursor.fetchone()
                if row:
                    agent_id = row[0]
                    cursor.execute(
                        "SELECT id FROM channels WHERE agent_id = ? AND name = ? AND id != ?",
                        (agent_id, updates['name'], channel_id)
                    )
                    if cursor.fetchone():
                        raise ValueError(
                            f"Channel '{updates['name']}' already exists for agent '{agent_id}'"
                        )
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            values = list(updates.values()) + [channel_id]
            cursor.execute(
                f"UPDATE channels SET {set_clause}, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                values
            )
            conn.commit()
            return cursor.rowcount > 0

    def delete_channel(self, channel_id: str) -> bool:
        with self._connect() as conn:
            cursor = conn.cursor()
            # Clear primary_channel_id on agents that reference this channel
            cursor.execute(
                "UPDATE agents SET primary_channel_id = NULL WHERE primary_channel_id = ?",
                (channel_id,)
            )
            cursor.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
            conn.commit()
            return cursor.rowcount > 0

    # ==================== Shared-Channel Inbox Methods ====================

    _INBOX_MAX_PER_CHANNEL = 100
    _INBOX_PREVIEW_LEN = 200

    def record_inbox_sender(self, channel_id: str, external_user_id: str,
                            alt_user_id: str = '', push_name: str = '',
                            is_group: bool = False, group_name: str = '',
                            preview: str = '') -> None:
        """Upsert an unmapped sender into the shared-channel inbox so the
        admin can assign them to an agent. Repeated messages bump the count
        and refresh identity hints/preview. Capped per channel (oldest-seen
        rows pruned) so a spammed public number can't grow it unboundedly."""
        preview = (preview or '')[:self._INBOX_PREVIEW_LEN]
        with self._connect() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO shared_channel_inbox
                    (id, channel_id, external_user_id, alt_user_id, push_name,
                     is_group, group_name, last_message)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id, external_user_id) DO UPDATE SET
                    alt_user_id = CASE WHEN excluded.alt_user_id != '' THEN excluded.alt_user_id ELSE alt_user_id END,
                    push_name = CASE WHEN excluded.push_name != '' THEN excluded.push_name ELSE push_name END,
                    group_name = CASE WHEN excluded.group_name != '' THEN excluded.group_name ELSE group_name END,
                    last_message = excluded.last_message,
                    message_count = message_count + 1,
                    last_seen = CURRENT_TIMESTAMP
            """, (str(uuid.uuid4()), channel_id, external_user_id,
                  alt_user_id or '', push_name or '',
                  1 if is_group else 0, group_name or '', preview))
            cursor.execute("""
                DELETE FROM shared_channel_inbox WHERE channel_id = ? AND id NOT IN (
                    SELECT id FROM shared_channel_inbox WHERE channel_id = ?
                    ORDER BY last_seen DESC LIMIT ?)
            """, (channel_id, channel_id, self._INBOX_MAX_PER_CHANNEL))
            conn.commit()

    def cleanup_expired_inbox_entries(self, retention_hours: int) -> int:
        """Remove unassigned senders inactive longer than ``retention_hours``."""
        with self._connect() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM shared_channel_inbox "
                "WHERE last_seen < datetime('now', ?)",
                (f'-{retention_hours} hours',),
            )
            conn.commit()
            return cursor.rowcount

    def get_inbox(self, channel_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM shared_channel_inbox WHERE channel_id = ? "
                "ORDER BY last_seen DESC", (channel_id,))
            return [dict(row) for row in cursor.fetchall()]

    def get_inbox_entry(self, entry_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM shared_channel_inbox WHERE id = ?", (entry_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def delete_inbox_entry(self, entry_id: str) -> bool:
        with self._connect() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM shared_channel_inbox WHERE id = ?", (entry_id,))
            conn.commit()
            return cursor.rowcount > 0

    # ==================== Pending Approval Methods ====================

    @staticmethod
    def _generate_pair_code() -> str:
        """Generate an EVN-XXXX pairing code (unambiguous charset)."""
        from backend.channels.pairing import generate_pair_code as _gen
        return _gen()

    def create_pending_approval(self, channel_id: str, external_user_id: str,
                                 user_name: Optional[str], pair_code: str,
                                 expires_at: str) -> str:
        """Create a pending approval record. Returns the record id."""
        record_id = str(uuid.uuid4())
        with self._connect() as conn:
            cursor = conn.cursor()
            cursor.execute("""\
                INSERT INTO channel_pending_approvals
                    (id, channel_id, external_user_id, user_name, pair_code, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (record_id, channel_id, external_user_id, user_name, pair_code, expires_at))
            conn.commit()
        return record_id

    def get_pending_approvals(self, channel_id: str) -> List[Dict[str, Any]]:
        """Return non-expired pending approvals for a channel."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("""\
                SELECT id, channel_id, external_user_id, user_name, pair_code, created_at, expires_at FROM channel_pending_approvals
                WHERE channel_id = ? AND expires_at > CURRENT_TIMESTAMP
                ORDER BY created_at DESC
            """, (channel_id,))
            return [dict(r) for r in cursor.fetchall()]

    def get_pending_approval_by_code(self, pair_code: str) -> Optional[Dict[str, Any]]:
        """Look up a pending approval by pair code (non-expired only)."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("""\
                SELECT id, channel_id, external_user_id, user_name, pair_code, created_at, expires_at FROM channel_pending_approvals
                WHERE pair_code = ? AND expires_at > CURRENT_TIMESTAMP
            """, (pair_code,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def update_pending_user_id(self, pending_id: str, external_user_id: str) -> bool:
        """Update the external_user_id on a pending approval (for admin-generated codes)."""
        with self._connect() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE channel_pending_approvals SET external_user_id = ? WHERE id = ?",
                (external_user_id, pending_id)
            )
            conn.commit()
            return cursor.rowcount > 0

    def approve_pending(self, pending_id: str) -> bool:
        """Approve a pending request: add user to allowed_users in channel config, delete pending.

        Auto-populates user_names from the pending approval's user_name when available
        (e.g. Telegram @username)."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            # Get pending record
            cursor.execute("SELECT id, channel_id, external_user_id, user_name, pair_code, created_at, expires_at FROM channel_pending_approvals WHERE id = ?", (pending_id,))
            pending = cursor.fetchone()
            if not pending:
                return False
            # Get channel
            cursor.execute("SELECT id, agent_id, type, name, config, enabled, created_at, updated_at FROM channels WHERE id = ?", (pending["channel_id"],))
            channel = cursor.fetchone()
            if not channel:
                return False
            # Parse config
            external_user_id = pending["external_user_id"]
            config = json.loads(channel["config"]) if channel["config"] else {}
            allowed = config.get("allowed_users", [])
            if external_user_id not in allowed:
                allowed.append(external_user_id)
            config["allowed_users"] = allowed
            # Auto-populate display name from the pending approval's user_name (e.g. Telegram @username)
            pending_user_name = (pending["user_name"] or "").strip()
            if pending_user_name:
                user_names = config.get("user_names", {})
                if external_user_id not in user_names:
                    user_names[external_user_id] = pending_user_name
                    config["user_names"] = user_names
            # Update channel config
            cursor.execute(
                "UPDATE channels SET config = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (json.dumps(config), pending["channel_id"])
            )
            # Delete pending record
            cursor.execute("DELETE FROM channel_pending_approvals WHERE id = ?", (pending_id,))
            conn.commit()
            return True

    def reject_pending(self, pending_id: str) -> bool:
        """Reject a pending request: delete the pending record."""
        with self._connect() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM channel_pending_approvals WHERE id = ?", (pending_id,))
            conn.commit()
            return cursor.rowcount > 0

    def cleanup_expired_approvals(self) -> int:
        """Delete all expired pending approvals. Returns count of deleted rows."""
        with self._connect() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM channel_pending_approvals WHERE expires_at <= CURRENT_TIMESTAMP"
            )
            conn.commit()
            return cursor.rowcount

    def is_user_allowed(self, channel_id: str, external_user_id: str) -> bool:
        """Check if user is in the allowlist for a channel."""
        with self._connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT config FROM channels WHERE id = ?", (channel_id,))
            row = cursor.fetchone()
            if not row:
                return False
        config = json.loads(row[0]) if row[0] else {}
        # If mode is 'open' or no allowlist configured, allow
        if config.get("mode") != "restricted":
            return True
        allowed = config.get("allowed_users", [])
        return external_user_id in allowed

    def _update_channel_config(self, channel_id: str, config: Dict[str, Any]) -> bool:
        """Low-level helper: persist channel config dict to DB."""
        with self._connect() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE channels SET config = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (json.dumps(config), channel_id)
            )
            conn.commit()
            return cursor.rowcount > 0

    def _get_channel_config(self, channel_id: str) -> Optional[Dict[str, Any]]:
        """Low-level helper: read and parse channel config."""
        with self._connect() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT config FROM channels WHERE id = ?", (channel_id,))
            row = cursor.fetchone()
            if not row:
                return None
        return json.loads(row[0]) if row[0] else {}

    def get_user_display_name(self, channel_id: str, external_user_id: str) -> str:
        """Get display name for an allowed user. Returns 'unknown' if not set."""
        config = self._get_channel_config(channel_id)
        if not config:
            return "unknown"
        user_names = config.get("user_names", {})
        return user_names.get(external_user_id, "unknown")

    def set_user_display_name(self, channel_id: str, external_user_id: str, name: str) -> bool:
        """Store display name for a user and remove from names_needed list."""
        config = self._get_channel_config(channel_id)
        if not config:
            return False
        user_names = config.get("user_names", {})
        user_names[external_user_id] = name
        config["user_names"] = user_names
        names_needed = config.get("names_needed", [])
        if external_user_id in names_needed:
            names_needed.remove(external_user_id)
            config["names_needed"] = names_needed
        return self._update_channel_config(channel_id, config)

    def needs_name(self, channel_id: str, external_user_id: str) -> bool:
        """Check if user has been approved but still needs to provide their name."""
        config = self._get_channel_config(channel_id)
        if not config:
            return False
        names_needed = config.get("names_needed", [])
        return external_user_id in names_needed

    def mark_name_needed(self, channel_id: str, external_user_id: str) -> bool:
        """Mark a newly approved user as needing to provide their name."""
        config = self._get_channel_config(channel_id)
        if not config:
            return False
        names_needed = config.get("names_needed", [])
        if external_user_id not in names_needed:
            names_needed.append(external_user_id)
            config["names_needed"] = names_needed
        return self._update_channel_config(channel_id, config)

    def approve_pending_with_name_needed(self, pending_id: str) -> Optional[str]:
        """Approve a pending request AND mark the user as needing to provide their name.

        Returns the external_user_id of the approved user, or None on failure.
        If the pending approval has a user_name (e.g. Telegram @username), it is used
        as the display name and the user is NOT marked as needing a name.
        """
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT id, channel_id, external_user_id, user_name, pair_code, created_at, expires_at FROM channel_pending_approvals WHERE id = ?", (pending_id,))
            pending = cursor.fetchone()
            if not pending:
                return None
            channel_id = pending["channel_id"]
            external_user_id = pending["external_user_id"]
            pending_user_name = (pending["user_name"] or "").strip()
            cursor.execute("SELECT id, agent_id, type, name, config, enabled, created_at, updated_at FROM channels WHERE id = ?", (channel_id,))
            channel = cursor.fetchone()
            if not channel:
                return None
            config = json.loads(channel["config"]) if channel["config"] else {}
            allowed = config.get("allowed_users", [])
            if external_user_id not in allowed:
                allowed.append(external_user_id)
            config["allowed_users"] = allowed
            # Auto-populate display name from pending approval if available
            if pending_user_name:
                user_names = config.get("user_names", {})
                if external_user_id not in user_names:
                    user_names[external_user_id] = pending_user_name
                    config["user_names"] = user_names
            else:
                # No name available — mark as needing one
                names_needed = config.get("names_needed", [])
                if external_user_id not in names_needed:
                    names_needed.append(external_user_id)
                config["names_needed"] = names_needed
            cursor.execute(
                "UPDATE channels SET config = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (json.dumps(config), channel_id)
            )
            cursor.execute("DELETE FROM channel_pending_approvals WHERE id = ?", (pending_id,))
            conn.commit()
            return external_user_id
