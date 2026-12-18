import httpx
import logging
import re
from datetime import datetime
from typing import Dict, Any, List, Optional
from config import settings
from token_service import token_service
from schemas import IncomingBillPayload

logger = logging.getLogger(__name__)

# Zoho Books wants a plain yyyy-MM-dd. Anything else comes back as
# "Invalid value passed for Invoice Date", which reads like a problem with the
# date itself rather than with its format.
#
# The values reaching here are not consistent: extraction produces a string,
# while an invoice whose date was corrected carries a datetime, which arrives
# as "2026-10-09T00:00:00". Normalise rather than trusting the caller - this is
# the last point before the money is booked.
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_DATE_FORMATS = (
    "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d",
    "%d-%b-%Y", "%d %b %Y", "%d.%m.%Y",
)


def _norm_gstin(value: Any) -> str:
    """Compare GSTINs ignoring case and spacing."""
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


# 2 digits, 5 letters, 4 digits, a letter, then 3 more. A PAN is 10 characters
# and matches none of it. The two share one field, so an unregistered vendor's
# PAN arrives where a GSTIN is expected - and Zoho's /contacts search rejects
# anything that is not GSTIN-shaped with "Invalid value passed for gst_no",
# which is what Faizan, Sana and Kaiser all hit.
GSTIN_PATTERN = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][0-9A-Z]{3}$")


def is_gstin(value: Any) -> bool:
    return bool(GSTIN_PATTERN.match(_norm_gstin(value)))


def as_zoho_date(value: Any) -> Any:
    """yyyy-MM-dd for Zoho, or the value untouched if it cannot be read."""
    if value is None:
        return value
    if isinstance(value, datetime):
        return value.date().isoformat()

    text = str(value).strip()
    if _ISO_DATE.match(text):
        return text

    # "2026-10-09T00:00:00" and "2026-10-09 00:00:00" - the date is the front.
    head = re.split(r"[T ]", text, 1)[0]
    if _ISO_DATE.match(head):
        return head

    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue

    # Unrecognised: pass it through and let Zoho reject it. Guessing a date on
    # a bill is worse than a clear failure.
    logger.warning("Could not normalise %r into a date for Zoho", value)
    return value

class ZohoBooksClient:
    def __init__(self):
        self.base_url = f"{settings.api_domain}/books/v3"

    async def _get_headers(self) -> Dict[str, str]:
        access_token = await token_service.get_valid_access_token()
        return {
            "Authorization": f"Zoho-oauthtoken {access_token}",
            "Content-Type": "application/json"
        }

    def _get_params(self, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        p = {"organization_id": settings.organization_id}
        if params:
            p.update(params)
        return p

    async def _request(self, method: str, endpoint: str, params: Optional[Dict[str, Any]] = None, json_data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        
        # We attempt the request. If it fails with 401 Unauthorized, we force refresh the token and retry once.
        max_retries = 1
        
        for attempt in range(max_retries + 1):
            headers = await self._get_headers()
            req_params = self._get_params(params)
            
            async with httpx.AsyncClient() as client:
                response = await client.request(method, url, headers=headers, params=req_params, json=json_data)
                
                if response.status_code == 401:
                    logger.warning(f"401 Unauthorized from Zoho Books (Attempt {attempt + 1}). Token might have been revoked or expired.")
                    if attempt < max_retries:
                        logger.info("Forcing token refresh and retrying...")
                        await token_service.refresh_access_token()
                        continue
                    else:
                        raise Exception("Failed to authenticate with Zoho Books even after retry.")
                
                # Capture actual JSON error message if possible before raising for status
                data = None
                try:
                    data = response.json()
                except Exception:
                    pass
                
                if response.status_code >= 400:
                    error_msg = data.get("message", response.text) if data else response.text
                    raise Exception(f"HTTP {response.status_code}: {error_msg}")
                    
                if data and data.get("code") != 0:
                    raise Exception(f"Zoho API Error: {data.get('message', 'Unknown Error')} (Code: {data.get('code')})")
                    
                return data or {}

    async def get_vendors(self, page: int = 1, per_page: int = 200) -> List[Dict[str, Any]]:
        """List all vendors."""
        params = {"page": page, "per_page": per_page}
        
        # We filter simply for vendors (Zoho Books defines Vendors as contact_type == 'vendor')
        params["contact_type"] = "vendor"
        data = await self._request("GET", "/contacts", params=params)
        return data.get("contacts", [])

    async def get_items(self, page: int = 1, per_page: int = 200) -> List[Dict[str, Any]]:
        """List all items."""
        params = {"page": page, "per_page": per_page}
        data = await self._request("GET", "/items", params=params)
        return data.get("items", [])

    async def get_chartofaccounts(self, page: int = 1, per_page: int = 200) -> List[Dict[str, Any]]:
        """List all chart of accounts."""
        params = {"page": page, "per_page": per_page}
        data = await self._request("GET", "/chartofaccounts", params=params)
        return data.get("chartofaccounts", [])

    async def get_bills(self, page: int = 1, per_page: int = 200) -> List[Dict[str, Any]]:
        """List all bills."""
        params = {"page": page, "per_page": per_page}
        data = await self._request("GET", "/bills", params=params)
        return data.get("bills", [])

    async def get_tds_taxes(self) -> List[Dict[str, Any]]:
        """List all active TDS taxes."""
        params = {
            "page": 1,
            "per_page": 100,
            "filter_by": "Taxes.All",
            "is_tds_request": "true",
            "usestate": "false"
        }
        data = await self._request("GET", "/settings/taxes", params=params)
        return data.get("taxes", [])

    async def get_standard_taxes(self) -> List[Dict[str, Any]]:
        """List all standard active taxes (excluding TDS)."""
        params = {
            "page": 1,
            "per_page": 100,
            "filter_by": "Taxes.Active"
        }
        data = await self._request("GET", "/settings/taxes", params=params)
        # Filter out TDS taxes to only get standard GST/IGST taxes
        taxes = data.get("taxes", [])
        return [t for t in taxes if t.get("tax_specific_type") != "tds"]

    async def get_vendor_by_gstin(self, gstin: str) -> Optional[Dict[str, Any]]:
        """Look up a vendor by their GSTIN."""
        if not gstin:
            return None
            
        if not is_gstin(gstin):
            # Zoho answers a non-GSTIN here with a 400, which surfaced in the
            # portal as "Invalid value passed for gst_no" and told nobody which
            # vendor or why.
            raise Exception(
                f"{gstin!r} is not a GSTIN, so no vendor can be looked up by it. "
                f"An unregistered vendor has a PAN and no GSTIN: set their Zoho "
                f"contact on the vendor record, then accept the invoice again."
            )

        params = {"gst_no": gstin, "contact_type": "vendor"}
        data = await self._request("GET", "/contacts", params=params)
        contacts = data.get("contacts", [])
        return contacts[0] if contacts else None

    async def get_bill(self, bill_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a specific bill by ID."""
        data = await self._request("GET", f"/bills/{bill_id}")
        return data.get("bill")
        
    async def get_contact(self, contact_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a specific contact by ID."""
        data = await self._request("GET", f"/contacts/{contact_id}")
        return data.get("contact")

    async def create_bill(self, bill_request: IncomingBillPayload) -> Dict[str, Any]:
        """Create a new bill."""
        vendor_id = None
        
        if bill_request.zoho_contact_id:
            vendor_id = bill_request.zoho_contact_id
        elif bill_request.vendor_gstin:
            # Never look a vendor up by OUR OWN GSTIN. Extraction reads the
            # buyer's GSTIN into vendor_gstin often enough, and any Zoho contact
            # that happens to carry it then swallows the bill. That is exactly
            # how an INNOVATECTURE rental was booked against "Royal Lotus View",
            # a contact registered under BizBoost's own GSTIN.
            #
            # verification_router guards its own matching this way, but this
            # lookup is a separate path and was not covered. Fail loudly:
            # booking against whichever contact holds the number is worse than
            # not booking at all, because the books end up wrong and nobody is
            # told.
            if _norm_gstin(bill_request.vendor_gstin) == _norm_gstin(settings.company_gstin):
                raise Exception(
                    "This invoice carries our own GSTIN as the vendor's, so the "
                    "vendor cannot be identified from it. Set the correct vendor "
                    "in the portal, then accept it again."
                )
            vendor = await self.get_vendor_by_gstin(bill_request.vendor_gstin)
            if not vendor:
                raise Exception(f"No vendor found with GSTIN: {bill_request.vendor_gstin}")
            vendor_id = vendor.get("contact_id")
            
        if not vendor_id:
            raise Exception("Cannot create bill: Vendor ID (zoho_contact_id) or GSTIN is missing.")
            
        contact_data = await self.get_contact(vendor_id)
        gst_treatment = contact_data.get("gst_treatment") if contact_data else ""
        # Zoho's own words: "Reverse charge should be applied on import of
        # services or purchases from unregistered vendors." Both halves of
        # that sentence matter - GitHub, Slack, Fatjoe and the other overseas
        # contacts are imports of services and need the same treatment as an
        # unregistered vendor, even though they are not unregistered.
        is_unregistered = gst_treatment in [
            "business_unregistered", "business_none", "consumer", "overseas",
        ]

        # A composition dealer pays GST out of their own turnover and cannot
        # charge it on an invoice, so there is no input credit to claim and
        # Zoho refuses tax, tax exemption and reverse charge alike:
        # "Tax or Tax Exemption or Reverse charge cannot be applied for
        # 'Registered Business - Composition'". The NON-GST fallback below is
        # exactly what triggers it. Send no tax fields at all for these.
        is_composition = "composition" in (gst_treatment or "")

        line_items = []
        for item in bill_request.line_items:
            rate = item.unit_price
            if rate is None:
                if item.amount is not None and item.quantity and item.quantity > 0:
                    rate = item.amount / item.quantity
                else:
                    rate = 0.0
                    
            line_payload = {
                "name": item.description,
                "description": item.description,
                "rate": rate,
                "quantity": item.quantity,
            }
            if item.account_id:
                line_payload["account_id"] = item.account_id
            else:
                line_payload["item_id"] = item.item_id if item.item_id else settings.default_item_id

            if item.hsn_sac:
                sanitized_hsn = "".join(filter(str.isdigit, str(item.hsn_sac)))
                if sanitized_hsn:
                    line_payload["hsn_or_sac"] = sanitized_hsn[:8]
            if is_composition:
                pass                        # see is_composition above
            elif item.tax_id:
                line_payload["tax_id"] = item.tax_id
            elif item.tax_exemption_code:
                line_payload["tax_exemption_code"] = item.tax_exemption_code
            elif not is_unregistered:
                line_payload["tax_exemption_code"] = "NON-GST"
                
            if getattr(bill_request, 'tds_tax_id', None):
                line_payload["tds_tax_id"] = bill_request.tds_tax_id
                
            line_items.append(line_payload)
            
        # The invoice charges GST, but no line is carrying it.
        #
        # The NON-GST fallback above is for a genuinely untaxed bill. When the
        # invoice itself shows tax and the reviewer has not set a tax_id - the
        # rate typed into the description instead of the TAX ID column, say -
        # that fallback books the bill at zero GST and reports success. The
        # Reimagineering bill RSPL/D/26-27/001 went to Zoho as 54,000 with no
        # tax at all that way, and nothing said so.
        #
        # Silently under-booking input credit is worse than refusing, so refuse.
        invoice_tax = sum(
            float(getattr(bill_request, f, None) or 0)
            for f in ("cgst", "sgst", "igst")
        ) or float(getattr(bill_request, "tax_total", None) or 0)

        if (invoice_tax > 0 and not is_composition and not is_unregistered
                and not any("tax_id" in li for li in line_items)):
            raise Exception(
                f"This invoice charges {invoice_tax:,.2f} in GST but no line item has a "
                f"tax selected, so Zoho would record the bill with none. Set the rate in "
                f"the TAX ID column - 'Apply GST to all rows' sets every line at once - "
                f"then accept it again."
            )

        payload = {
            "vendor_id": vendor_id,
            "date": as_zoho_date(bill_request.invoice_date),
            "bill_number": bill_request.invoice_number,
            "line_items": line_items,
        }

        if is_unregistered:
            # An unregistered vendor cannot charge GST, so under RCM the
            # liability is ours and the bill has to say so. Zoho refuses it
            # otherwise: "Reverse charge should be applied on import of
            # services or purchases from unregistered vendors."
            #
            # This is also the only way tax attaches to such a bill at all -
            # there is no tax on the invoice to carry over, which is why the
            # tax fields above are left off for these vendors.
            payload["is_reverse_charge_applied"] = True

        data = await self._request("POST", "/bills", json_data=payload)
        return data.get("bill", {})

    async def add_bill_comment(self, bill_id: str, description: str) -> Dict[str, Any]:
        """Add a comment to a bill."""
        payload = {"description": description}
        data = await self._request("POST", f"/bills/{bill_id}/comments", json_data=payload)
        return data.get("comment", {})

zoho_books_client = ZohoBooksClient()
