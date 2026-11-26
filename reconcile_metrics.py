"""
Account for every figure on the metrics page, item by item.

Received should equal Processed + Duplicates Blocked + Not an Invoice. When it
does not, the difference is one of a small number of things, and this names
which - rather than leaving a gap nobody can explain, which is how the October
numbers went three rounds before anyone understood them.

    python reconcile_metrics.py --from 2026-11-01
    python reconcile_metrics.py --from 2026-11-01 --to 2026-11-30
    python reconcile_metrics.py                      # all time
"""
import argparse
from datetime import datetime

from pymongo import MongoClient

from config import settings

parser = argparse.ArgumentParser()
parser.add_argument("--from", dest="start", default=None, help="YYYY-MM-DD")
parser.add_argument("--to", dest="end", default=None, help="YYYY-MM-DD")
args = parser.parse_args()

window = {}
if args.start:
    window["$gte"] = datetime.fromisoformat(args.start)
if args.end:
    window["$lte"] = datetime.fromisoformat(args.end)
date_filter = {"created_at": window} if window else {}

client = MongoClient(settings.mongo_uri, serverSelectionTimeoutMS=20000)
db = client["invoice_db"]

label = f"{args.start or 'the beginning'} to {args.end or 'now'}"
print(f"Window: {label}\n")

# --- Received -------------------------------------------------------------
# One row per email or Drive batch, written by the poller BEFORE the backend
# sees anything. A row with no created_at predates the counter and can never
# match a date filter - which is why All Time and a month can disagree.
email_rows = list(db["invoice_email_metrics"].find(date_filter))
received = sum(r.get("total_invoices_received", 0) for r in email_rows)
undated = db["invoice_email_metrics"].count_documents({"created_at": {"$exists": False}})

print(f"RECEIVED               {received:>5}   ({len(email_rows)} poller rows)")
if undated and not window:
    print(f"   of which undated    {undated:>5}   seeded by hand, invisible to any date filter")

# --- Processed ------------------------------------------------------------
invoices = list(db["invoices"].find(date_filter, {
    "vendor_name": 1, "invoice_number": 1, "status": 1, "created_at": 1,
    "deleted_at": 1, "drive_file_id": 1, "gmail_message_id": 1,
    "invoice_data.invoice_number": 1,
}))
deleted = [i for i in invoices if i.get("deleted_at")]
print(f"PROCESSED              {len(invoices):>5}   (of which {len(deleted)} deleted)")

# --- Duplicates -----------------------------------------------------------
dupes = list(db["duplicate_metrics"].find(date_filter))
blocked = sum(d.get("total_blocked", 0) for d in dupes)
print(f"DUPLICATES BLOCKED     {blocked:>5}")

# --- Not an invoice -------------------------------------------------------
skipped = list(db["skipped_documents"].find(date_filter))
print(f"NOT AN INVOICE         {len(skipped):>5}")

expected = len(invoices) + blocked + len(skipped)
gap = received - expected
print("-" * 58)
print(f"Processed + Duplicates + Not an Invoice = {expected}")
print(f"Received                                 = {received}")
print(f"DIFFERENCE                               = {gap:+}\n")

if gap == 0:
    print("Everything is accounted for.")
else:
    print("WHAT THE DIFFERENCE USUALLY IS\n")

    # An invoice the poller never counted: posted straight to the API, by
    # Swagger or a test script. It is processed, but was never "received".
    uncounted = [i for i in invoices
                 if not i.get("gmail_message_id") and not i.get("drive_file_id")]
    if uncounted:
        print(f"  {len(uncounted)} invoice(s) arrived with no Gmail or Drive id, so the")
        print("  poller never counted them as received. Posted directly to the API:")
        for i in uncounted[:10]:
            number = i.get("invoice_number") or (i.get("invoice_data") or {}).get("invoice_number")
            print(f"     {i.get('vendor_name') or '?'}  {number or '?'}  {i.get('created_at')}")
        print()

    # Duplicates and skips that nothing polled. These never incremented the
    # received counter, so each one is a whole unit of the difference.
    direct_dupes = [d for d in dupes if d.get("source") == "direct"]
    direct_skips = [s for s in skipped if s.get("source") == "direct"]
    if direct_dupes or direct_skips:
        print(f"  {len(direct_dupes) + len(direct_skips)} outcome(s) were posted straight to the")
        print("  API, with no Gmail or Drive id, so nothing counted them as received:")
        for d in direct_dupes[:10]:
            print(f"     duplicate  {d.get('reason')}  {d.get('pdf_filename') or '?'}  {d.get('created_at')}")
        for s in direct_skips[:10]:
            print(f"     skipped    {s.get('pdf_filename') or '?'}  {s.get('created_at')}")
        print()

    unlabelled = [d for d in dupes if not d.get("source")]
    if unlabelled:
        print(f"  {len(unlabelled)} duplicate(s) predate source tracking, so where they came")
        print("  from cannot be told from the record. Line their timestamps up")
        print("  against the received rows below.")
        print()

    # A duplicate blocked in this window whose original arrived in another
    # one. The block counts here; nothing else about it does.
    originals = {i["_id"] for i in invoices}
    orphan_dupes = [d for d in dupes if d.get("original_id") not in originals]
    if orphan_dupes:
        print(f"  {len(orphan_dupes)} duplicate(s) blocked here are copies of invoices from")
        print("  outside this window, so only the block falls inside it:")
        for d in orphan_dupes[:10]:
            print(f"     {d.get('reason')}  of {str(d.get('original_id'))[:8]}  {d.get('created_at')}")
        print()

    if gap > 0:
        print(f"  {gap} file(s) were received but produced nothing at all - extraction")
        print("  failed, or the POST to the backend did not arrive. Check the")
        print("  ingestion log for 'Unstract failed' and 'Error sending'.")

print("\nRECEIVED, AS THE POLLER COUNTED IT")
print("   Each row is one email or one Drive batch, written before the backend")
print("   saw anything. Line these up against the outcomes below: an outcome")
print("   with no row beside it was posted straight to the API.")
for row in sorted(email_rows, key=lambda r: r.get("created_at") or datetime.min):
    print(f"   {str(row.get('created_at'))[:16]}  +{row.get('total_invoices_received', 0)}")

print("\nINVOICES IN THIS WINDOW")
for i in sorted(invoices, key=lambda x: x.get("created_at") or datetime.min):
    number = i.get("invoice_number") or (i.get("invoice_data") or {}).get("invoice_number")
    source = "drive" if i.get("drive_file_id") and not i.get("gmail_message_id") else \
             "gmail" if i.get("gmail_message_id") else "DIRECT"
    mark = " [deleted]" if i.get("deleted_at") else ""
    print(f"   {str(i.get('created_at'))[:16]}  {source:6}  "
          f"{(i.get('vendor_name') or '?')[:26]:28} {str(number)[:20]:22}{mark}")

if dupes:
    print("\nDUPLICATES BLOCKED IN THIS WINDOW")
    for d in sorted(dupes, key=lambda x: x.get("created_at") or datetime.min):
        print(f"   {str(d.get('created_at'))[:16]}  {(d.get('source') or 'unknown'):8} "
              f"{d.get('reason'):16} of {str(d.get('original_id'))[:8]}")

if skipped:
    print("\nNOT INVOICES")
    for s in skipped:
        print(f"   {str(s.get('created_at'))[:16]}  {s.get('pdf_filename')}  -  {s.get('reason')}")
