from __future__ import annotations
import os
import sys
import typer

from confgrab.fetch import FetchClient
from confgrab.pipeline import run
from confgrab.adapters.interspeech import InterspeechAdapter
from confgrab.adapters.acl import ACLAnthologyAdapter
from confgrab.adapters.iclr import ICLROpenReviewAdapter
from confgrab.adapters.neurips import NeurIPSOpenReviewAdapter

app = typer.Typer(add_completion=False)

@app.command()
def fetch(
    venue: str = typer.Argument(..., help="Conference: interspeech | acl | emnlp | naacl | iclr | neurips (more later)"),
    year: int = typer.Option(..., help="Year (e.g., 2025). For ACL/EMNLP/NAACL, use 0 for full history."),
    out: str = typer.Option("./out", help="Output directory"),
    qps: float = typer.Option(2.0, help="Requests per second"),
    min_delay: float = typer.Option(0.2, help="Min jitter delay"),
    max_delay: float = typer.Option(1.0, help="Max jitter delay"),
    timeout: int = typer.Option(60, help="HTTP timeout seconds"),
    download_pdf: bool = typer.Option(True, help="Download PDFs"),
    parquet_batch: int = typer.Option(500, help="Parquet batch size"),
):
    os.makedirs(out, exist_ok=True)
    state_db = os.path.join(out, "manifest", "crawl_state.sqlite")

    client = FetchClient(qps=qps, min_delay=min_delay, max_delay=max_delay, timeout=timeout,
                         user_agent="confgrab/0.1 (polite downloader)")
    try:
        v = venue.lower().strip()
        if v in ("interspeech","is","isca"):
            if year <= 0:
                raise typer.BadParameter("For interspeech, --year must be a positive integer like 2025.")
            adapter = InterspeechAdapter(client)
        elif v in ("neurips","nips"):
            adapter = NeurIPSOpenReviewAdapter(client)
        elif v in ("iclr",):
            # OpenReview venue ICLR.cc/<year>/Conference. year==0 means full history.
            adapter = ICLROpenReviewAdapter(client)
        elif v in ("acl", "emnlp", "naacl"):
            # ACL Anthology keyword filter. year==0 means full history.
            adapter = ACLAnthologyAdapter(client, venue=v.upper())
        else:
            raise typer.BadParameter(f"Unknown venue: {venue}. Currently supported: interspeech, acl, emnlp, naacl, iclr, neurips")

        run(adapter, year=year, out_dir=out, state_db=state_db, download_pdf=download_pdf,
            parquet_batch=parquet_batch, skip_ok=True)
    finally:
        client.session.close()

def main():
    # A single-command Typer app accepts the venue directly. Keep the documented
    # "fetch VENUE" spelling and existing "VENUE" invocations at the same entry.
    args = sys.argv[1:]
    app(args=args[1:] if args[:1] == ["fetch"] else args)


if __name__ == "__main__":
    main()