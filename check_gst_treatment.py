"""
What GST treatment Zoho holds for a vendor - and what that means for their bills.

The treatment on the Zoho contact, not the invoice, decides how create_bill is
allowed to send tax:

    business_gst / business_registered  regular dealer. Tax goes on the line
                                        items as normal.
    business_registered_composition     composition dealer. Zoho REFUSES tax,
                                        tax exemption and reverse charge, so
                                        the bill is booked with no GST at all.
    business_unregistered / none        unregistered. No tax on the invoice;
                                        reverse charge is applied instead.
    overseas                            import of services; reverse charge.

A contact set to the wrong treatment is invisible until a bill comes out wrong,
because the push succeeds either way. That is worth checking whenever a vendor
charges GST on their invoice and Zoho records none.

Read-only. Touches nothing.

    python check_gst_treatment.py                     # every vendor in our master
    python check_gst_treatment.py reimagineering treebo
    python check_gst_treatment.py --odd               # only the ones worth a look
"""
import argparse
import asyncio

from motor.motor_asyncio import AsyncIOMotorClient

from config import settings
from zoho_client import zoho_books_client

REGULAR = {"business_gst", "business_registered", "business_gst_registered"}
NO_TAX_ALLOWED = {"business_registered_composition", "business_composition"}
UNREGISTERED = {"business_unregistered", "business_none", "consumer"}

MEANING = {
    "regular": "tax goes on the line items as normal",
    "composition": "Zoho records NO GST on these bills, whatever the invoice says",
    "unregistered": "no GST; reverse charge is applied instead",
    "other": "check this one by hand",
}


def classify(treatment: str) -> str:
    t = (treatment or "").lower()
    if t in REGULAR:
        return "regular"
    if t in NO_TAX_ALLOWED or "composition" in t:
        return "composition"
    if t in UNREGISTERED:
        return "unregistered"
    return "other"


async def fetch_all():
    out, page = [], 1
    while True:
        batch = await zoho_books_client.get_vendors(page=page, per_page=200)
        if not batch:
            return out
        out.extend(batch)
        page += 1


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("terms", nargs="*", help="match these vendor names; default is all")
    ap.add_argument("--odd", action="store_true",
                    help="show only composition, unregistered and unrecognised")
    args = ap.parse_args()

    client = AsyncIOMotorClient(settings.mongo_uri, serverSelectionTimeoutMS=20000)
    ours = {
        (v.get("vendor_name") or "").strip().lower()
        for v in await client["invoice_db"]["vendors"].find({}, {"vendor_name": 1}).to_list(None)
    }

    print("Reading Zoho...")
    contacts = await fetch_all()
    print(f"  {len(contacts)} vendor contacts\n")

    terms = [t.lower() for t in args.terms]
    rows = []
    for c in contacts:
        name = c.get("contact_name") or ""
        if terms and not any(t in name.lower() for t in terms):
            continue
        # Without a name filter, only vendors we actually bill are interesting.
        if not terms and name.strip().lower() not in ours:
            continue

        treatment = c.get("gst_treatment") or ""
        kind = classify(treatment)
        if args.odd and kind == "regular":
            continue
        rows.append((name, c.get("gst_no") or "-", treatment or "(not set)", kind))

    if not rows:
        print("Nothing matched.")
        return

    rows.sort(key=lambda r: (r[3] != "composition", r[0].lower()))
    print(f"{'CONTACT':42} {'GSTIN':18} {'TREATMENT':36} WHAT IT MEANS")
    print("-" * 118)
    for name, gstin, treatment, kind in rows:
        print(f"{name[:40]:42} {gstin[:16]:18} {treatment[:34]:36} {MEANING[kind]}")

    flagged = [r for r in rows if r[3] == "composition" and r[1] != "-"]
    if flagged:
        print("\n" + "!" * 70)
        print("A composition dealer cannot charge GST, so Zoho books their bills")
        print("with none. If any of these DO show GST on their invoices, the")
        print("treatment on the Zoho contact is wrong - not the invoice, and not")
        print("our code. Fix it in Zoho Books > Contacts > Edit > GST Treatment,")
        print("then re-push the affected bills.")
        for name, gstin, _, _ in flagged:
            print(f"   {name}  ({gstin})")


if __name__ == "__main__":
    asyncio.run(main())
