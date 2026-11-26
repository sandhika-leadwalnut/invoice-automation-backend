"""
Remove test artefacts from a time window, so the metrics mean something again.

Testing leaves invoices, duplicate counters and Drive seen-records behind. They
are indistinguishable from real ones on the dashboard, and they are why
Received stopped reconciling against Processed + Duplicates + Not an Invoice.

This HARD deletes. Soft deletion will not do: Processed deliberately counts
deleted invoices, because a count that drops when someone tidies up leaves a
gap nobody can explain. A test invoice has to actually go.

Nothing here touches Zoho, and it refuses outright to remove an invoice that
reached Zoho - deleting the portal's record of a bill in the books is how the
two end up disagreeing with no way to spot it.

    python purge_test_data.py --from "2026-11-13T07:00" --to "2026-11-13T07:30"
    python purge_test_data.py --from "..." --to "..." --apply
"""
import argparse
from datetime import datetime

from pymongo import MongoClient

from config import settings

parser = argparse.ArgumentParser()
parser.add_argument("--from", dest="start", required=True, help="YYYY-MM-DDTHH:MM (UTC)")
parser.add_argument("--to", dest="end", required=True, help="YYYY-MM-DDTHH:MM (UTC)")
parser.add_argument("--apply", action="store_true", help="actually delete")
parser.add_argument(
    "--forget-drive-files", action="store_true",
    help="also clear the seen-records, so those Drive files can be ingested "
         "again. ONLY do this once the files are out of the folder: leave them "
         "there and the poller re-ingests them within a minute, and the counts "
         "go straight back up.",
)
args = parser.parse_args()

start = datetime.fromisoformat(args.start)
end = datetime.fromisoformat(args.end)
window = {"$gte": start, "$lt": end}

client = MongoClient(settings.mongo_uri, serverSelectionTimeoutMS=20000)
db = client["invoice_db"]

print(f"Window: {start} to {end}  (UTC)\n")

# --- Invoices --------------------------------------------------------------
invoices = list(db["invoices"].find({"created_at": window}))

in_zoho = [i for i in invoices if i.get("zoho_bill_id") or i.get("status") in ("accepted", "paid")]
removable = [i for i in invoices if i not in in_zoho]

if in_zoho:
    print(f"REFUSING TO TOUCH ({len(in_zoho)}) - these reached Zoho:")
    for i in in_zoho:
        data = i.get("invoice_data") or {}
        print(f"   {str(i['_id'])[:8]}  {(i.get('vendor_name') or '?')[:26]:28} "
              f"{str(i.get('invoice_number') or data.get('invoice_number'))[:20]:22} "
              f"[{i.get('status')}]")
    print("   Removing the portal's record of a bill that is in the books leaves")
    print("   the two disagreeing. Correct it in Zoho first if it is wrong.\n")

from_email = [i for i in removable if i.get("gmail_message_id")]

if removable:
    print(f"INVOICES TO DELETE ({len(removable)}):")
    for i in removable:
        data = i.get("invoice_data") or {}
        marks = []
        if i.get("deleted_at"):
            marks.append("already soft-deleted")
        if i.get("gmail_message_id"):
            marks.append("ARRIVED BY EMAIL")
        mark = f"  [{', '.join(marks)}]" if marks else ""
        print(f"   {str(i['_id'])[:8]}  {str(i.get('created_at'))[:16]}  "
              f"{(i.get('vendor_name') or '?')[:26]:28} "
              f"{str(i.get('invoice_number') or data.get('invoice_number'))[:20]:22}{mark}")
else:
    print("INVOICES TO DELETE (0)")

if from_email:
    # Test uploads come in through Drive or straight to the API. Something a
    # vendor actually emailed is a real bill until proven otherwise, and a
    # window wide enough to catch one is a window that is too wide.
    print(f"\n!! {len(from_email)} of those arrived by EMAIL, so they are probably real")
    print("   invoices rather than test data. Narrow the window to exclude them.")
    print("   Refusing to go further.")
    raise SystemExit(1)

# --- Duplicate counters ----------------------------------------------------
dupes = list(db["duplicate_metrics"].find({"created_at": window}))
print(f"\nDUPLICATE COUNTERS TO DELETE ({len(dupes)}):")
for d in dupes:
    print(f"   {str(d.get('created_at'))[:16]}  {(d.get('source') or 'unknown'):8} "
          f"{d.get('reason'):16} of {str(d.get('original_id'))[:8]}")

# --- Received counters -----------------------------------------------------
# Removed too, or the window's Received stays high while everything it counted
# disappears - trading one mismatch for another.
received = list(db["invoice_email_metrics"].find({"created_at": window}))
received_total = sum(r.get("total_invoices_received", 0) for r in received)
print(f"\nRECEIVED COUNTERS TO DELETE ({len(received)} rows, {received_total} files):")
for r in received:
    print(f"   {str(r.get('created_at'))[:16]}  +{r.get('total_invoices_received', 0)}")

# --- Skipped and Drive seen-records ---------------------------------------
skipped = list(db["skipped_documents"].find({"created_at": window}))
print(f"\nNOT-AN-INVOICE RECORDS TO DELETE ({len(skipped)}):")
for s in skipped:
    print(f"   {str(s.get('created_at'))[:16]}  {s.get('pdf_filename')}")

# Clearing these makes the poller treat those Drive files as new again. That
# is right only when the files have been taken OUT of the folder - otherwise
# they are re-downloaded, re-counted as received and re-processed on the next
# poll, and the figures go straight back up. Opt-in for that reason.
seen = list(db["seen_drive_files"].find({"last_seen_at": window})) if args.forget_drive_files else []
all_seen_in_window = db["seen_drive_files"].count_documents({"last_seen_at": window})

if args.forget_drive_files:
    print(f"\nDRIVE SEEN-RECORDS TO CLEAR ({len(seen)}):")
    for s in seen:
        print(f"   {s.get('pdf_filename') or s['_id']}")
    print("\n   Make sure these files are no longer in the Drive folder. If they")
    print("   are, the next poll picks them up again and undoes this.")
elif all_seen_in_window:
    print(f"\nDRIVE SEEN-RECORDS ({all_seen_in_window}) - keeping them.")
    print("   Those files stay ignored, which is what you want while they are")
    print("   still sitting in the folder. Use --forget-drive-files only after")
    print("   removing them from Drive.")

print("\n" + "-" * 60)
total = len(removable) + len(dupes) + len(received) + len(skipped) + len(seen)
print(f"{total} record(s) across 5 collections")

if not args.apply:
    print("\nDry run. Nothing deleted. Re-run with --apply.")
    raise SystemExit(0)
if not total:
    print("\nNothing to do.")
    raise SystemExit(0)

if removable:
    db["invoices"].delete_many({"_id": {"$in": [i["_id"] for i in removable]}})
if dupes:
    db["duplicate_metrics"].delete_many({"_id": {"$in": [d["_id"] for d in dupes]}})
if received:
    db["invoice_email_metrics"].delete_many({"_id": {"$in": [r["_id"] for r in received]}})
if skipped:
    db["skipped_documents"].delete_many({"_id": {"$in": [s["_id"] for s in skipped]}})
if seen:
    db["seen_drive_files"].delete_many({"_id": {"$in": [s["_id"] for s in seen]}})

print(f"\nDeleted {total} record(s). Nothing was sent to Zoho.")
print("Re-run reconcile_metrics.py to check the figures now agree.")
