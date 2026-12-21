import os
import re
import uuid
import logging
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Optional, Dict, Any, Tuple
import httpx

from config import settings
from schemas import NormalizedWhatsAppMessage

IST = ZoneInfo("Asia/Kolkata")

logger = logging.getLogger(__name__)


def clean_phone_number(raw_phone: str) -> str:
    """
    Normalizes phone numbers to standard international format without '+', e.g., '919876543210'.
    Strips WhatsApp suffix IDs like '@c.us' or '@s.whatsapp.net'.
    """
    if not raw_phone:
        return ""
    # Remove @suffix if present
    cleaned = raw_phone.split("@")[0]
    # Remove any non-digit character
    cleaned = re.sub(r"\D", "", cleaned)
    # If 10 digits (India domestic), prepend country code 91 if appropriate
    if len(cleaned) == 10 and (cleaned.startswith("6") or cleaned.startswith("7") or cleaned.startswith("8") or cleaned.startswith("9")):
        cleaned = "91" + cleaned
    return cleaned


def detect_event_type(caption: str) -> str:
    """
    Determines whether a message/caption corresponds to a LOGIN or LOGOUT event.
    Handles varied phrasing used by field trainers.
    """
    text = (caption or "").lower().strip()
    
    # Patterns for logout/check-out
    logout_patterns = [
        r"\blog\s*out\b",
        r"\bcheck\s*out\b",
        r"\bcheckout\b",
        r"\blogout\b",
        r"\bbye\b",
        r"\bdepart\b",
        r"\bdeparture\b",
        r"\bday\s*end\b",
        r"\bout\b"
    ]
    # Patterns for login/check-in
    login_patterns = [
        r"\blog\s*in\b",
        r"\bcheck\s*in\b",
        r"\bcheckin\b",
        r"\blogin\b",
        r"\barriv(al|ed|e)\b",
        r"\bstart\b",
        r"\bday\s*start\b",
        r"\bin\b"
    ]

    for pat in logout_patterns:
        if re.search(pat, text):
            return "LOGOUT"

    for pat in login_patterns:
        if re.search(pat, text):
            return "LOGIN"

    return "UNKNOWN"


class WhatsAppService:
    def __init__(self):
        self.designated_group_id = settings.WHATSAPP_GROUP_ID
        self.media_storage_dir = Path(settings.MEDIA_STORAGE_DIR)
        self.media_storage_dir.mkdir(parents=True, exist_ok=True)
        self._instance_phone = None

    def get_green_api_host(self) -> str:
        """
        Returns the official dedicated host for Green-API based on instance prefix (e.g., 7107.api.greenapi.com).
        Falls back to api.greenapi.com for maximum network resilience.
        """
        inst_id = str(settings.GREEN_API_INSTANCE_ID or "").strip()
        if len(inst_id) >= 4 and inst_id[:4].isdigit():
            return f"https://{inst_id[:4]}.api.greenapi.com"
        return "https://api.greenapi.com"

    def get_instance_phone(self) -> str:
        """
        Retrieves or returns the cached WhatsApp phone number associated with the Green-API instance.
        """
        if self._instance_phone:
            return self._instance_phone

        inst_id = settings.GREEN_API_INSTANCE_ID
        token = settings.GREEN_API_TOKEN
        if not inst_id or not token:
            return ""

        try:
            url = f"{self.get_green_api_host()}/waInstance{inst_id}/getSettings/{token}"
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(url)
                if resp.status_code == 200:
                    wid = resp.json().get("wid", "")
                    self._instance_phone = clean_phone_number(wid)
                    return self._instance_phone
        except Exception as e:
            logger.warning(f"Could not fetch instance phone from Green-API: {e}")
        
        return ""

    def is_target_group(self, group_id: Optional[str], chat_name: Optional[str] = None) -> bool:
        """
        Validates that the incoming message is STRICTLY from the 'Robotex India Trainers' WhatsApp group.
        Personal direct chats (@c.us) or unrelated groups are strictly rejected.
        """
        if not group_id or not group_id.endswith("@g.us"):
            return False

        # Match by configured group ID if set
        if self.designated_group_id and self.designated_group_id != "*":
            target = self.designated_group_id.lower().strip()
            if target in group_id.lower():
                return True
            # Reject if group ID is configured and doesn't match
            return False

        # Match by group name
        if chat_name:
            cn = chat_name.lower().strip()
            if "robotex india trainers" in cn or ("robotex" in cn and "trainer" in cn):
                return True

        return False

    def parse_webhook_payload(self, payload: Dict[str, Any], provider: Optional[str] = None) -> Optional[NormalizedWhatsAppMessage]:
        """
        Parses different webhook vendor structures into NormalizedWhatsAppMessage.
        Supports:
          1. Green-API (outgoingWebhook / incomingMessageReceived)
          2. WhatsApp Cloud API (Meta Graph API)
          3. Generic Custom Webhook Payload
        """
        provider = (provider or settings.WHATSAPP_PROVIDER).lower()

        try:
            if provider == "green_api":
                return self._parse_green_api(payload)
            elif provider == "cloud_api":
                return self._parse_cloud_api(payload)
            else:
                return self._parse_generic(payload)
        except Exception as e:
            logger.error(f"Error parsing webhook payload with provider '{provider}': {e}", exc_info=True)
            return None

    def _parse_green_api(self, payload: Dict[str, Any]) -> Optional[NormalizedWhatsAppMessage]:
        type_webhook = payload.get("typeWebhook")
        if type_webhook not in ["incomingMessageReceived", "outgoingMessageReceived"]:
            return None

        message_data = payload.get("messageData", {})
        sender_data = payload.get("senderData", {})
        
        group_id = sender_data.get("chatId", "")
        chat_name = sender_data.get("chatName")

        # Robust sender phone resolution (handles group outgoing messages sent from linked phone)
        sender_raw = (
            sender_data.get("sender") or 
            sender_data.get("senderId") or 
            payload.get("instanceData", {}).get("wid")
        )
        if not sender_raw and not str(group_id).endswith("@g.us"):
            sender_raw = group_id
        if not sender_raw and type_webhook == "outgoingMessageReceived":
            sender_raw = self.get_instance_phone()

        sender_phone = clean_phone_number(sender_raw or "")
        sender_name = sender_data.get("senderName") or sender_data.get("senderContactName")
        if not sender_name and sender_phone == self.get_instance_phone():
            sender_name = "Gaurav Kale"
        message_id = payload.get("idMessage", str(uuid.uuid4()))
        timestamp_sec = payload.get("timestamp", int(datetime.utcnow().timestamp()))
        timestamp = datetime.fromtimestamp(timestamp_sec, tz=IST).replace(tzinfo=None)

        type_message = message_data.get("typeMessage")
        media_url = None
        caption = ""

        if type_message == "imageMessage":
            file_message_data = message_data.get("fileMessageData", {})
            media_url = file_message_data.get("downloadUrl") or message_data.get("downloadUrl") or payload.get("downloadUrl")
            caption = file_message_data.get("caption") or message_data.get("caption") or ""
        elif type_message in ["textMessage", "extendedTextMessage"]:
            # Text message without image
            caption = message_data.get("textMessageData", {}).get("textMessage", "")
        else:
            # Check for alternative green-api payload schema
            if "downloadUrl" in message_data:
                media_url = message_data.get("downloadUrl")
                caption = message_data.get("caption", "")

        return NormalizedWhatsAppMessage(
            message_id=message_id,
            sender_phone=sender_phone,
            sender_name=sender_name,
            group_id=group_id,
            chat_name=chat_name,
            caption=caption,
            timestamp=timestamp,
            media_url=media_url,
            media_type="image" if media_url else "text",
            raw_payload=payload
        )

    def _parse_cloud_api(self, payload: Dict[str, Any]) -> Optional[NormalizedWhatsAppMessage]:
        entry = payload.get("entry", [{}])[0]
        changes = entry.get("changes", [{}])[0]
        value = changes.get("value", {})
        
        messages = value.get("messages", [])
        if not messages:
            return None

        msg = messages[0]
        message_id = msg.get("id", str(uuid.uuid4()))
        sender_phone = clean_phone_number(msg.get("from", ""))
        timestamp_sec = int(msg.get("timestamp", datetime.utcnow().timestamp()))
        timestamp = datetime.fromtimestamp(timestamp_sec)
        
        # In Cloud API group messages have context or recipient_id
        group_id = msg.get("group_id") or value.get("metadata", {}).get("phone_number_id")
        
        caption = ""
        media_url = None
        media_type = msg.get("type")

        if media_type == "image":
            image_data = msg.get("image", {})
            media_url = image_data.get("id")  # In Cloud API, this is the media ID to fetch url
            caption = image_data.get("caption", "")
        elif media_type == "text":
            caption = msg.get("text", {}).get("body", "")

        contacts = value.get("contacts", [{}])
        sender_name = contacts[0].get("profile", {}).get("name") if contacts else None

        return NormalizedWhatsAppMessage(
            message_id=message_id,
            sender_phone=sender_phone,
            sender_name=sender_name,
            group_id=group_id,
            caption=caption,
            timestamp=timestamp,
            media_url=media_url,
            media_type=media_type,
            raw_payload=payload
        )

    def _parse_generic(self, payload: Dict[str, Any]) -> Optional[NormalizedWhatsAppMessage]:
        """
        Generic normalized JSON format for custom webhook adapters, Baileys, or testing.
        """
        sender_phone = clean_phone_number(str(payload.get("sender_phone") or payload.get("from") or ""))
        if not sender_phone:
            return None

        timestamp_val = payload.get("timestamp")
        if isinstance(timestamp_val, (int, float)):
            timestamp = datetime.fromtimestamp(timestamp_val)
        elif isinstance(timestamp_val, str):
            try:
                timestamp = datetime.fromisoformat(timestamp_val)
            except Exception:
                timestamp = datetime.utcnow()
        else:
            timestamp = datetime.utcnow()

        return NormalizedWhatsAppMessage(
            message_id=str(payload.get("message_id") or uuid.uuid4()),
            sender_phone=sender_phone,
            sender_name=payload.get("sender_name"),
            group_id=payload.get("group_id"),
            caption=str(payload.get("caption") or ""),
            timestamp=timestamp,
            media_url=payload.get("media_url") or payload.get("image_url"),
            media_type=payload.get("media_type", "image"),
            raw_payload=payload
        )

    async def download_media(self, media_url_or_id: str, sender_phone: str) -> Optional[str]:
        """
        Downloads the media file and saves it locally. Returns the local file path.
        """
        if not media_url_or_id:
            return None

        # Check if already a local file path (e.g. testing)
        if os.path.exists(media_url_or_id):
            return media_url_or_id

        filename = f"{sender_phone}_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}.jpg"
        target_path = self.media_storage_dir / filename

        try:
            # Handle WhatsApp Cloud API media id download
            if settings.WHATSAPP_PROVIDER == "cloud_api" and settings.WHATSAPP_CLOUD_API_TOKEN:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    # Step 1: Query Graph API to get media download URL
                    graph_url = f"https://graph.facebook.com/v19.0/{media_url_or_id}"
                    headers = {"Authorization": f"Bearer {settings.WHATSAPP_CLOUD_API_TOKEN}"}
                    res = await client.get(graph_url, headers=headers)
                    if res.status_code == 200:
                        direct_url = res.json().get("url")
                        # Step 2: Download binary
                        bin_res = await client.get(direct_url, headers=headers)
                        target_path.write_bytes(bin_res.content)
                        return str(target_path)
            
            # Direct HTTP URL (Green-API, Twilio, or generic hosted media)
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                res = await client.get(media_url_or_id)
                if res.status_code == 200:
                    target_path.write_bytes(res.content)
                    logger.info(f"Successfully downloaded media to {target_path}")
                    return str(target_path)
                else:
                    logger.warning(f"Failed to download media from {media_url_or_id}, status: {res.status_code}")
                    return None
        except Exception as e:
            logger.error(f"Error downloading media from {media_url_or_id}: {e}", exc_info=True)
            return None

    async def fetch_recent_group_messages(self, minutes: int = 1440) -> list:
        """
        Polls Green-API lastIncomingMessages AND lastOutgoingMessages to retrieve recent group photos.
        Provides a fail-safe backstop so no attendance login/logout is ever missed,
        including outgoing messages sent by the instance owner.
        """
        inst_id = settings.GREEN_API_INSTANCE_ID
        token = settings.GREEN_API_TOKEN
        if settings.WHATSAPP_PROVIDER != "green_api" or not inst_id or not token:
            return []

        messages = []
        try:
            host = self.get_green_api_host()
            async with httpx.AsyncClient(timeout=25.0) as client:
                # 1. Fetch incoming messages from other group members
                url_inc = f"{host}/waInstance{inst_id}/lastIncomingMessages/{token}?minutes={minutes}"
                resp_inc = await client.get(url_inc)
                if resp_inc.status_code == 200:
                    data_inc = resp_inc.json()
                    if isinstance(data_inc, list):
                        messages.extend(data_inc)

                # 2. Fetch outgoing messages sent from the instance owner's phone
                url_out = f"{host}/waInstance{inst_id}/lastOutgoingMessages/{token}?minutes={minutes}"
                resp_out = await client.get(url_out)
                if resp_out.status_code == 200:
                    data_out = resp_out.json()
                    if isinstance(data_out, list):
                        messages.extend(data_out)

            target_messages = []
            seen_ids = set()
            for m in messages:
                cid = m.get("chatId", "")
                mid = m.get("idMessage")
                if mid and mid in seen_ids:
                    continue
                if mid:
                    seen_ids.add(mid)
                if self.is_target_group(cid, m.get("chatName")):
                    target_messages.append(m)
            return target_messages
        except Exception as e:
            logger.error(f"Error fetching recent messages from Green-API: {e}")
            return []

    def parse_green_api_history_message(self, item: dict) -> Optional[NormalizedWhatsAppMessage]:
        """
        Normalizes a message dictionary from Green-API's lastIncomingMessages or lastOutgoingMessages endpoint.
        """
        if item.get("typeMessage") != "imageMessage":
            return None
        media_url = item.get("downloadUrl")
        if not media_url:
            return None

        sender_phone = clean_phone_number(item.get("senderId") or item.get("sender") or "")
        # If outgoing message or missing senderId, fallback to instance owner's phone number
        if not sender_phone and (item.get("type") == "outgoing" or not item.get("senderId")):
            sender_phone = self.get_instance_phone()

        if not sender_phone:
            return None

        sender_name = item.get("senderName")
        if not sender_name and sender_phone == self.get_instance_phone():
            sender_name = "Gaurav Kale"

        ts = item.get("timestamp")
        timestamp = datetime.fromtimestamp(ts, tz=IST).replace(tzinfo=None) if ts else datetime.now(IST).replace(tzinfo=None)

        return NormalizedWhatsAppMessage(
            message_id=item.get("idMessage", str(uuid.uuid4())),
            sender_phone=sender_phone,
            sender_name=sender_name,
            group_id=item.get("chatId"),
            chat_name=item.get("chatName") or "Robotex India Trainers",
            caption=item.get("caption") or "",
            timestamp=timestamp,
            media_url=media_url,
            media_type="image",
            raw_payload=item
        )


whatsapp_service = WhatsAppService()

