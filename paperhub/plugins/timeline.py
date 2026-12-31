"""A paper counts once per view. All timestamps are normalized to UTC."""

from collections import Counter
from datetime import datetime, timezone


def utc(value):
    if value is None:
        return None
    try:
        s = str(value).strip()
        if len(s) == 4 and s.isdigit():
            return s if int(s) > 0 else None  # year only; do not invent a day
        if len(s) == 7 and s[4] == "-":
            datetime.strptime(s, "%Y-%m")
            return s
        if len(s) >= 9 and s.replace(".", "", 1).isdigit():
            return datetime.fromtimestamp(float(s), timezone.utc)
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def bucket(date, granularity):
    if date is None:
        return None
    if isinstance(date, str):
        length = {"month": 7, "year": 4}.get(granularity)
        return date[:length] if length and len(date) >= length else None
    if granularity == "week":
        year, week, _ = date.isocalendar()
        return f"{year:04d}-W{week:02d}"
    return date.date().isoformat()[: {"year": 4, "month": 7, "day": 10}[granularity]]


def timeline(db, granularity="month", basis="added", period=None, page=1, page_size=25):
    counts = Counter()
    missing = 0
    records = []
    # A paper can have multiple copies. Use the latest known file modification.
    with db.connect() as c:
        if basis == "modified":
            dates = {}
            for r in c.execute("SELECT paper_id,mtime FROM paper_files WHERE paper_id IS NOT NULL"):
                value = utc(r["mtime"])
                if isinstance(value, datetime) and (r[0] not in dates or value > dates[r[0]]):
                    dates[r[0]] = value
        for p in c.execute("SELECT id,title,source,created_at,published_at FROM papers ORDER BY id DESC"):
            v = (
                dates.get(p["id"])
                if basis == "modified"
                else utc(p["created_at" if basis == "added" else "published_at"])
            )
            key = bucket(v, granularity)
            if key is None:
                missing += 1
                continue
            counts[key] += 1
            if key == period:
                records.append(
                    dict(
                        paper_id=p["id"],
                        title=p["title"],
                        source=p["source"],
                        date=v if isinstance(v, str) else v.date().isoformat(),
                    )
                )
    if period:
        records.sort(key=lambda x: x["date"], reverse=True)
        return dict(
            period=period,
            total=len(records),
            items=records[(page - 1) * page_size : page * page_size],
            page=page,
        )
    return dict(
        basis=basis,
        granularity=granularity,
        total=sum(counts.values()),
        missing=missing,
        periods=len(counts),
        timeline=[dict(period=k, count=counts[k]) for k in sorted(counts)],
    )


def downloads(db, granularity, basis, period, page, page_size, tz, sid, browser):
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    from paperhub.vault.recovery import verified

    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ValueError("时区不可用，请选择 UTC 或检查 tzdata 安装。") from exc
    by_event = basis == "downloads"
    selected, matched = {}, set()
    with db.connect() as c:
        c.execute("BEGIN")
        papers = c.execute(
            """SELECT count(DISTINCT e.paper_id) FROM vault_events e
            JOIN papers p ON p.id=e.paper_id WHERE (? IS NULL OR e.source=?)""",
            (sid, sid),
        ).fetchone()[0]
        for row in verified(c, sid, browser):
            pid = row["paper_id"]
            matched.add(pid)
            key = row["event_id"] if by_event else pid
            if key not in selected or basis == "last_download":
                selected[key] = row
    counts, records = Counter(), []
    for row in selected.values():
        dt = utc(row["completed"])
        if not isinstance(dt, datetime):
            continue
        local = dt.astimezone(zone)
        key = bucket(local, granularity)
        counts[key] += 1
        if key == period:
            records.append(dict(dict(row), date=local.isoformat(timespec="seconds")))
    if period:
        records.sort(key=lambda r: (r["completed"], r["event_id"]), reverse=True)
        return dict(
            period=period,
            total=len(records),
            items=records[(page - 1) * page_size : page * page_size],
            page=page,
            tz=tz,
            unit="event" if by_event else "paper",
        )
    return dict(
        basis=basis,
        granularity=granularity,
        tz=tz,
        unit="event" if by_event else "paper",
        total=sum(counts.values()),
        missing=papers - len(matched),
        periods=len(counts),
        timeline=[dict(period=k, count=counts[k]) for k in sorted(counts)],
    )
