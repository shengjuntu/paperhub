"""Common OpenReview v1/v2 discovery with explicit failures for partial pages."""

import datetime
import json
import re


def value(field):
    if isinstance(field, dict):
        return field.get("value", field.get("name", field.get("text")))
    return field


class OpenReviewAdapter:
    source = "openreview"

    def __init__(self, client, *, track="Conference", accepted_only=False):
        self.client = client
        self.track = track
        self.accepted_only = accepted_only

    def accepted(self, note, venue_id):
        content = note.get("content", {})
        decision = str(value(content.get("decision")) or "").strip().lower()
        if decision:
            return bool(re.match(r"^(?:weak |strong )?accept(?:ed)?\b", decision))
        identifier = value(content.get("venueid"))
        if identifier:
            return identifier == venue_id
        venue = str(value(content.get("venue")) or "").lower()
        return self.venue.lower() in venue and not any(
            term in venue for term in ("submitted", "submission", "reject", "withdraw", "desk reject")
        )

    def pages(self, endpoint, query):
        offset = 0
        while True:
            params = dict(query, limit=1000, offset=offset)
            response = self.client.api_get(endpoint, params=params)
            if response.status_code in (400, 404) and "content.venueid" in params:
                params["content"] = json.dumps({"venueid": params.pop("content.venueid")})
                response = self.client.api_get(endpoint, params=params)
            if not offset and response.status_code in (400, 404):
                return
            response.raise_for_status()
            data = response.json()
            notes = data.get("notes", data.get("results"))
            if not isinstance(notes, list):
                raise ValueError("OpenReview 返回的条目格式有误")
            yield from notes
            offset += len(notes)
            count = data.get("count")
            if count is not None and offset < count:
                if not notes:
                    raise ValueError("OpenReview 分页提前结束")
            elif len(notes) < 1000 or count is not None:
                return

    def venue_id(self, year):
        return f"{self.venue}.cc/{year}/{self.track}"

    def year_notes(self, year):
        venue_id = self.venue_id(year)
        for version in (2, 1):
            endpoint = (
                "https://api2.openreview.net/notes" if version == 2 else "https://api.openreview.net/notes"
            )
            types = ["Submission", "Blind_Submission"] if version == 2 else ["Blind_Submission", "Submission"]
            if self.accepted_only:
                types.insert(0, "Accepted_Submission")
            queries = [{"invitation": f"{venue_id}/-/{kind}"} for kind in types]
            if version == 2:
                queries.append({"content.venueid": venue_id})
            for query in queries:
                yielded = False
                accepted_invitation = query.get("invitation", "").endswith("/-/Accepted_Submission")
                for note in self.pages(endpoint, query):
                    if self.accepted_only and not (accepted_invitation or self.accepted(note, venue_id)):
                        continue
                    yielded = True
                    yield self._note_to_record(note, year=year)
                if yielded:
                    return

    def iter_papers(self, year):
        years = [year] if year > 0 else range(self.first_year, datetime.date.today().year + 2)
        for current_year in years:
            yield from self.year_notes(current_year)
