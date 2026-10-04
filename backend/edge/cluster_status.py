"""Bounded cluster diagnostics, excluding lease tokens, credentials and paths."""

import json
from ..config import settings
from ..db import connect
from ..adapters.database import dialect


def snapshot():
    with connect(timeout=3) as con:
        stamp = dialect(con).clock(con)
        domains = [
            dict(r) for r in con.execute("SELECT kind,partitions FROM stream_domains")
        ]
        nodes = []
        for row in con.execute(
            "SELECT n.kind,n.owner,n.session,n.expires_at,n.report,count(l.partition_id) AS owned FROM stream_nodes n LEFT JOIN stream_leases l ON l.kind=n.kind AND l.owner=n.session AND l.expires_at>? GROUP BY n.kind,n.owner,n.session,n.expires_at,n.report ORDER BY n.expires_at DESC LIMIT 200",
            (stamp,),
        ):
            nodes.append(
                {
                    "kind": row["kind"],
                    "node": row["owner"],
                    "live": row["expires_at"] > stamp,
                    "lease_remaining_seconds": round(
                        max(0, row["expires_at"] - stamp), 1
                    ),
                    "owned_partitions": row["owned"],
                    "report": json.loads(row["report"]),
                }
            )
        for domain in domains:
            domain["owned_partitions"] = con.execute(
                "SELECT count(*) FROM stream_leases WHERE kind=? AND expires_at>?",
                (domain["kind"], stamp),
            ).fetchone()[0]
            domain["unassigned_partitions"] = (
                domain["partitions"] - domain["owned_partitions"]
            )
        progress = con.execute(
            "SELECT count(*) AS stations,MIN(watermark) AS oldest_fixed_time FROM stream_checkpoints"
        ).fetchone()
        failed = con.execute(
            "SELECT count(*) FROM association_cursors WHERE error IS NOT NULL AND updated_at>?",
            (stamp - 3600,),
        ).fetchone()[0]
        return {
            "multi_node": settings.stream_cluster_enabled,
            "domains": domains,
            "nodes": nodes,
            "checkpoint_stations": progress["stations"],
            "oldest_fixed_time": progress["oldest_fixed_time"],
            "association_retrying_groups": failed,
            "database_time": stamp,
            "lease_seconds": settings.stream_lease_seconds,
        }
