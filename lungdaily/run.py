"""Command line entry point.

  python -m lungdaily.run all            collect -> process -> amplify (then build separately or with --build)
  python -m lungdaily.run write          collect -> write articles into the ready queue (scheduled mode)
  python -m lungdaily.run publish-slot   publish one ready article if a slot is due, then build + share
  python -m lungdaily.run collect
  python -m lungdaily.run process
  python -m lungdaily.run build
  python -m lungdaily.run amplify
  python -m lungdaily.run check-handles a,b,c  look up X handles (name, bio, followers) before adding voices
  python -m lungdaily.run linkedin-test    send the newest article to the Make webhook once (setup)
  python -m lungdaily.run linkedin-post <name>  post one approved round-up (content/linkedin/<name>.txt + .png)
  python -m lungdaily.run linkedin         share new articles on the LinkedIn page (after deploy)
  python -m lungdaily.run follow           follow relevant respiratory accounts on X
  python -m lungdaily.run social           after deploy: LinkedIn + Bluesky + "you've been featured" emails
  python -m lungdaily.run from-url <url> [category]  write an article from a press release / announcement link
  python -m lungdaily.run patients-monthly [force]  "Living with lung conditions" monthly draft (Buttondown, tag patients)
  python -m lungdaily.run qa <content/qa/file.md>   publish an email Q&A (answers as given) at the next slot
  python -m lungdaily.run newsletter [force]  create this week's newsletter in Buttondown (+ language editions)
  python -m lungdaily.run linkedin-digest [force]  email the twice-weekly LinkedIn round-up draft to the editor
  python -m lungdaily.run congress-daily   during a congress: today's congress email as a Buttondown draft
  python -m lungdaily.run skipped          list items skipped as too thin (14 days) and the latest held articles
  python -m lungdaily.run reshares         check X for shares of LungDaily now and print the sharing-loop report
  python -m lungdaily.run tracker [N]      read up to N published Approvals/Policy articles into the open-data tracker
  python -m lungdaily.run author-tags [force]  email the editor the likely LinkedIn profiles of new authors to tag
  python -m lungdaily.run qa-invite [force]  email this week's Q&A invitation drafts to the editor
  python -m lungdaily.run visits           save website visitor counts from GoatCounter to data/visits.json
  python -m lungdaily.run opportunities [force|approve <id>|reject <id>|linkedin]  jobs & fellowships (config/opportunities.yaml)
  python -m lungdaily.run release <slug> publish a held article
  python -m lungdaily.run discard <slug> drop a held article
"""
from __future__ import annotations

import os
import sys

from . import amplify, build, collect, follow, images, process
from .util import log


def _tracker() -> None:
    """Fill the open-data tracker for newly published articles (never stops the run)."""
    try:
        from . import tracker_data
        tracker_data.update()
    except Exception as e:
        log.error("Tracker update failed: %s", e)


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 1
    cmd = argv[0]
    if cmd == "collect":
        collect.run()
    elif cmd == "process":
        process.run()
    elif cmd == "build":
        build.build()
    elif cmd == "amplify":
        amplify.run()
    elif cmd == "check-handles" and len(argv) > 1:
        from .sources.x import lookup_handles
        for u in lookup_handles([h.strip().lstrip("@") for h in argv[1].replace(" ", ",").split(",") if h.strip()]):
            print("HANDLE", u)
    elif cmd == "linkedin-test":
        from . import linkedin_share
        return 0 if linkedin_share.send_test() else 3
    elif cmd == "linkedin-post" and len(argv) > 1:
        from . import linkedin_share
        return 0 if linkedin_share.post_roundup(argv[1]) else 3
    elif cmd == "linkedin":
        from . import linkedin_share
        linkedin_share.run_pending()
    elif cmd == "follow":
        follow.run()
    elif cmd == "linkedin-learn":
        from . import linkedin_share
        n = linkedin_share.learn_tags(argv[1] if len(argv) > 1 else None)
        log.info("LinkedIn: %d new people learned from page-post tags", n)
    elif cmd == "social":
        from . import bluesky, featured, linkedin_share
        try:   # learn people tagged by hand in page posts, so new posts tag them too
            linkedin_share.learn_tags()
        except Exception as e:
            log.error("LinkedIn tag learning failed: %s", e)
        for name, fn in (("LinkedIn", linkedin_share.run_pending), ("Bluesky", bluesky.run_pending)):
            try:
                fn()
            except Exception as e:   # one channel failing must not stop the others
                log.error("%s sharing failed: %s", name, e)
        try:
            featured.summary(featured.run())
        except Exception as e:
            log.error("Featured emails failed: %s", e)
        try:   # sharing loop: who reshared LungDaily (X search once a day) + run-summary table
            from . import reshares
            reshares.check_x()
            reshares.write_summary()
        except Exception as e:
            log.error("Reshare tracking failed: %s", e)
    elif cmd == "featured-test":
        from . import featured
        return 0 if featured.send_test() else 3
    elif cmd == "from-url" and len(argv) > 1:
        from . import submit
        slug = submit.from_url(argv[1], argv[2] if len(argv) > 2 else "", os.environ.get("IN_SOURCE_TEXT", ""))
        build.build()
        return 0 if slug else 2
    elif cmd == "qa" and len(argv) > 1:
        from . import submit
        slug = submit.qa(argv[1])
        build.build()
        return 0 if slug else 2
    elif cmd == "congress-daily":
        from . import newsletter
        newsletter.congress_daily(force=len(argv) > 1 and argv[1] == "force")
    elif cmd == "skipped":
        from .process import SKIPPED, HELD
        from .util import read_json
        for r in sorted(read_json(SKIPPED, []), key=lambda r: r["at"]):
            print(f"{r['at'][:16]}  {r['kind']:6}  {r.get('score') or '':>4}  {r['title'][:90]}  — {r['why'][:80]}  {r.get('url') or ''}")
        for h in read_json(HELD, [])[-20:]:
            print(f"HELD {h['created_at'][:16]}  {h['headline'][:90]}  — {'; '.join(h['checker']['issues'])[:100]}")
    elif cmd == "reshares":
        from . import reshares
        reshares.check_x(force=True)
        print("\n".join(reshares.summary_lines()))
        reshares.write_summary()
    elif cmd == "author-tags" and argv[1:2] == ["zernio-test"]:
        from . import author_tags
        return 0 if author_tags.zernio_test() else 3
    elif cmd == "author-tags" and argv[1:2] == ["test-prepare"]:
        from . import author_tags
        return 0 if author_tags.test_prepare(argv[2] if len(argv) > 2 else "") else 3
    elif cmd == "author-tags" and argv[1:2] == ["test-send"] and len(argv) > 3:
        from . import author_tags
        return 0 if author_tags.test_send(argv[2], argv[3]) else 3
    elif cmd == "author-tags" and argv[1:2] == ["check"] and len(argv) > 2:
        from . import author_tags
        return 0 if author_tags.check(argv[2]) else 3
    elif cmd == "author-tags":
        from . import author_tags
        author_tags.run(force=len(argv) > 1 and argv[1] == "force")
    elif cmd == "linkedin-digest":
        from . import linkedin_digest
        linkedin_digest.run(force=len(argv) > 1 and argv[1] == "force")
    elif cmd == "newsletter":
        from . import newsletter
        newsletter.run(force=len(argv) > 1 and argv[1] == "force")
        newsletter.patients_monthly()       # first Friday of the month only
    elif cmd == "top10":
        # top10 create [YYYY-MM] [force] · top10 approve [YYYY-MM] (reviewer in env TOP10_REVIEWER)
        # · top10 preview [YYYY-MM] (PDFs marked FOR REVIEW into ./top10-preview)
        from pathlib import Path
        from . import top10
        sub = argv[1] if len(argv) > 1 else "create"
        month = next((a for a in argv[2:] if len(a) == 7 and a[4] == "-"), None)
        if sub == "create":
            top10.create(month, force="force" in argv[2:])
        elif sub == "approve":
            if not top10.approve(month, os.environ.get("TOP10_REVIEWER", "").strip()):
                return 2
        if sub in ("create", "preview"):
            for p in top10.preview(month, Path("top10-preview")):
                log.info("Top 10 preview PDF: %s", p)
    elif cmd == "patients-monthly":
        from . import newsletter
        newsletter.patients_monthly(force=len(argv) > 1 and argv[1] == "force")
    elif cmd == "tracker":
        from . import tracker_data
        tracker_data.update(int(argv[1]) if len(argv) > 1 else None)
        build.build()
    elif cmd == "qa-invite":
        from . import qa_invite
        qa_invite.run(force=len(argv) > 1 and argv[1] == "force")
    elif cmd == "all":
        collect.run()
        stats = process.run()
        process.publish_slot()
        _tracker()
        build.build()
        amplify.run(stats)
    elif cmd == "write":
        collect.run()
        stats = process.run()
        _tracker()
        from . import visits
        visits.safe_update()
        build.build()
        amplify.run(stats)
    elif cmd == "publish-slot":
        process.publish_slot()
        _tracker()
        build.build()
        amplify.run()
    elif cmd == "opportunities":
        from . import opportunities
        return opportunities.run(argv[1:])
    elif cmd == "visits":
        from . import visits
        visits.safe_update()
    elif cmd == "add-image" and len(argv) > 2:
        images.add_image(argv[1], argv[2], argv[3] if len(argv) > 3 else "")
    elif cmd in ("release", "discard") and len(argv) > 1:
        ok = (process.release if cmd == "release" else process.discard)(argv[1])
        log.info("%s %s: %s", cmd, argv[1], "done" if ok else "not found in held queue")
        if ok and cmd == "release":
            _tracker()
            build.build()
            amplify.run()
        return 0 if ok else 2
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
