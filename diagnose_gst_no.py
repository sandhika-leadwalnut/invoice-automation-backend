"""
Why an invoice fails with "Invalid value passed for gst_no".

Zoho's contact search rejects anything that is not GSTIN-shaped. An
unregistered vendor has a PAN and no GSTIN, and the PAN arrives in the same
vendor_gstin field - so the lookup is made with a PAN and Zoho answers 400.

This prints, for each matching invoice: what is in vendor_gstin, whether it is
a GSTIN or a PAN or neither, and whether the vendor master can resolve the
vendor WITHOUT the GSTIN (by vendor_id or by name). If it can, the invoice
will push once this fix is deployed; if it cannot, the vendor needs a
zoho_contact_id on their record first.

Read-only. Writes nothing.

    python diagnose_gst_no.py                       # every live invoice with a non-GSTIN
    python diagnose_gst_no.py faizan sana kaiser    # only these vendors
"""
import asyncio
import re
import sys

from motor.motor_asyncio import AsyncIOMotorClient

from config import settings
from zoho_client import is_gstin, _norm_gstin

PAN_PATTERN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")


def shape(value):
    code = _norm_gstin(value)
    if not code:
        return "empty"
    if is_gstin(code):
        return "GSTIN"
    if PAN_PATTERN.match(code):
        return "PAN (unregistered vendor)"
    return f"neither ({len(code)} chars)"


async def main():
    terms = [t.lower() for t in sys.argv[1:]]

    client = AsyncIOMotorClient(settings.mongo_uri, serverSelectionTimeoutMS=20000)
    db = client["invoice_db"]
    invoices, vendors = db["invoices"], db["vendors"]

    docs = await invoices.find({"deleted_at": {"$exists": False}}).to_list(None)

    rows = []
    for doc in docs:
        data = doc.get("accepted_data") or doc.get("edited_data") or doc.get("invoice_data") or {}
        name = doc.get("vendor_name") or data.get("vendor_name") or ""
        if terms and not any(t in name.lower() for t in terms):
            continue

        gstin = doc.get("vendor_gstin") or data.get("vendor_gstin")
        if not terms and is_gstin(gstin):
            continue        # nothing wrong with these

        # Can the vendor be resolved without the GSTIN?
        vendor = None
        vendor_id = doc.get("vendor_id") or data.get("vendor_id")
        if vendor_id:
            vendor = await vendors.find_one({"vendor_id": vendor_id})
        if not vendor and name:
            vendor = await vendors.find_one(
                {"vendor_name": re.compile(f"^{re.escape(name.strip())}$", re.IGNORECASE)}
            )

        rows.append({
            "name": name or "?",
            "number": data.get("invoice_number") or doc.get("invoice_number") or "(none)",
            "status": doc.get("status"),
            "gstin": gstin,
            "shape": shape(gstin),
            "vendor": vendor,
        })

    if not rows:
        print("Nothing matched.")
        return

    print(f"\n{len(rows)} invoice(s):\n")
    blocked = []
    for r in rows:
        print(f"  {r['name'][:30]:32} {str(r['number'])[:18]:20} [{r['status']}]")
        print(f"      vendor_gstin : {r['gstin']!r}  -> {r['shape']}")
        v = r["vendor"]
        if not v:
            print("      vendor master: NO RECORD - add the vendor first")
            blocked.append(r)
        elif not v.get("zoho_contact_id"):
            print(f"      vendor master: {v.get('vendor_name')} but NO zoho_contact_id")
            blocked.append(r)
        else:
            print(f"      vendor master: {v.get('vendor_name')} -> "
                  f"zoho_contact_id {v.get('zoho_contact_id')}  [resolves without GSTIN]")
        print()

    print("-" * 68)
    if blocked:
        print(f"{len(blocked)} invoice(s) still cannot push: the vendor has no")
        print("zoho_contact_id on record, so there is nothing to book the bill")
        print("against. Add it with add_one_vendor.py, then accept again.")
    else:
        print("All of these resolve by vendor_id or name, so the GSTIN is never")
        print("needed and they will push once the fix is deployed.")


if __name__ == "__main__":
    asyncio.run(main())
