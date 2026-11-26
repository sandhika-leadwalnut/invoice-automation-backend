"""
Work out the data warnings for invoices already in the database.

Warnings are computed at ingestion, so everything that arrived before the
check existed has none - including the ElproDigital invoice that started this,
which billed 45,000 with no GST and was only noticed when the vendor re-issued.

This runs the same check over what is already there. It writes nothing but
data_warnings: no status changes, no deletions, nothing sent to Zoho.

    python backfill_data_warnings.py                    # look only
    python backfill_data_warnings.py --apply
    python backfill_data_warnings.py --status pending --apply
"""
import argparse
import asyncio

from motor.motor_asyncio import AsyncIOMotorClient

from config import settings
from verification_router import _find_vendor_doc, _invoice_warnings

NOT_DELETED = {"deleted_at": {"$exists": False}}


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="append", default=[],
                    help="limit to these statuses; repeatable. Default: all live invoices.")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    client = AsyncIOMotorClient(settings.mongo_uri, serverSelectionTimeoutMS=20000)
    invoices = client["invoice_db"]["invoices"]

    query = dict(NOT_DELETED)
    if args.status:
        query["status"] = {"$in": args.status}

    docs = await invoices.find(query).to_list(None)
    if not docs:
        print("No invoices matched.")
        return

    changed, unchanged = [], 0
    counts = {}

    for doc in docs:
        # The payload the reviewer sees, which is what the warnings describe.
        payload = doc.get("accepted_data") or doc.get("edited_data") or doc.get("invoice_data")
        if not isinstance(payload, dict):
            continue

        vendor = await _find_vendor_doc(payload)
        warnings = _invoice_warnings(payload, vendor)

        before = [w.get("code") for w in (doc.get("data_warnings") or [])]
        after = [w["code"] for w in warnings]
        if before == after:
            unchanged += 1
            continue

        for code in after:
            counts[code] = counts.get(code, 0) + 1

        changed.append((doc, payload, warnings))

    if changed:
        print(f"WOULD CHANGE ({len(changed)}):\n")
        for doc, payload, warnings in changed:
            name = doc.get("vendor_name") or payload.get("vendor_name") or "?"
            number = payload.get("invoice_number") or doc.get("invoice_number") or "(no number)"
            labels = ", ".join(w["label"] for w in warnings) or "(cleared)"
            print(f"   {name[:28]:30} {str(number)[:20]:22} [{doc.get('status')}]  {labels}")

    print("\n" + "-" * 62)
    print(f"{len(changed)} to update, {unchanged} already correct")
    if counts:
        print("\nBy warning:")
        for code, n in sorted(counts.items(), key=lambda kv: -kv[1]):
            print(f"   {code:20} {n}")

    if counts.get("no_gst"):
        print("\n   Each 'no_gst' is a registered vendor who charged none. Some are")
        print("   legitimate - exempt supplies, reverse charge - but any that are")
        print("   not are worth raising with the vendor NOW. A correction sent")
        print("   later arrives under the same invoice number and has to be")
        print("   untangled from a duplicate.")

    if not args.apply:
        print("\nDry run. Nothing written.")
        return
    if not changed:
        print("\nNothing to do.")
        return

    for doc, _, warnings in changed:
        await invoices.update_one({"_id": doc["_id"]}, {"$set": {"data_warnings": warnings}})

    print(f"\nUpdated {len(changed)} invoice(s). Only data_warnings was written.")


if __name__ == "__main__":
    asyncio.run(main())
