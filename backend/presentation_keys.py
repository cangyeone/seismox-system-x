"""Stable cache identities shared by independent producers and consumers."""

import hashlib
import json


def fingerprint(event):
    fields = {
        k: event.get(k)
        for k in (
            "id",
            "origin_time",
            "latitude",
            "longitude",
            "depth_km",
            "magnitude",
            "magnitude_type",
            "place",
            "source",
            "status",
            "version",
        )
    }
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:24]
