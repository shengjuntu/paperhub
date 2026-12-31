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
