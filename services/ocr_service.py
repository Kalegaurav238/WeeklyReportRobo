import re
import json
import logging
from datetime import datetime, date, time
from typing import Optional, Tuple
from pathlib import Path

from config import settings
from schemas import OCRExtractionResult

logger = logging.getLogger(__name__)


class OCRService:
    def __init__(self):
        self.provider = settings.VISION_PROVIDER.lower()

    async def extract_attendance_data(
        self, 
        image_path: Optional[str], 
        caption: str, 
        fallback_timestamp: datetime
    ) -> OCRExtractionResult:
        """
        Extracts date, timestamp, and location from image watermarks (Timestamp Camera).
        Falls back to WhatsApp message timestamp if image is absent or OCR fails.
        """
        event_type = self._detect_event_type(caption)

        # If no image provided, immediately return fallback
        if not image_path or not Path(image_path).exists():
            return OCRExtractionResult(
                event_type=event_type,
                date_str=fallback_timestamp.strftime("%Y-%m-%d"),
                time_str=fallback_timestamp.strftime("%H:%M:%S"),
                location_text=None,
                ocr_confidence=0.0,
                ocr_verified=False,
                raw_text=caption
            )

        # Attempt Vision / OCR extraction based on configured provider
        result = None
        if self.provider == "gemini" and settings.GEMINI_API_KEY:
            result = await self._extract_with_gemini(image_path, caption)
        elif self.provider == "openai" and settings.OPENAI_API_KEY:
            result = await self._extract_with_openai(image_path, caption)
        elif self.provider == "tesseract":
            result = self._extract_with_tesseract(image_path, caption)

        # If extraction succeeded and found date/time
        if result and result.time_str and result.date_str:
            result.ocr_verified = True
            if result.event_type == "UNKNOWN" or not result.event_type:
                result.event_type = event_type
            return result

        # Fallback to message received timestamp
        logger.warning(f"OCR verification failed or incomplete for {image_path}. Falling back to WhatsApp message timestamp.")
        return OCRExtractionResult(
            event_type=event_type,
            date_str=fallback_timestamp.strftime("%Y-%m-%d"),
            time_str=fallback_timestamp.strftime("%H:%M:%S"),
            location_text=result.location_text if result else None,
            ocr_confidence=0.1,
            ocr_verified=False,
            raw_text=f"Fallback to WhatsApp timestamp. OCR result: {result.raw_text if result else 'None'}"
        )

    def _detect_event_type(self, text: str) -> str:
        """Helper to classify LOGIN or LOGOUT from text."""
        from services.whatsapp_service import detect_event_type
        return detect_event_type(text)

    async def _extract_with_gemini(self, image_path: str, caption: str) -> Optional[OCRExtractionResult]:
        """
        Uses Google Gemini Multimodal Vision to inspect Timestamp Camera watermarks.
        """
        try:
            from google import genai
            from PIL import Image

            client = genai.Client(api_key=settings.GEMINI_API_KEY)
            img = Image.open(image_path)
            # Optimize image size for lightning-fast multimodal OCR (reduce from 5MB to ~150KB)
            if max(img.size) > 1280:
                img.thumbnail((1280, 1280), Image.Resampling.LANCZOS)

            prompt = (
                "You are an expert OCR and attendance verification system. "
                "The image contains a burned watermark from the 'Timestamp Camera' app, which typically stamps "
                "the date, time, and address/geolocation onto the photo. "
                "Analyze the image watermark and caption to extract the following details in valid JSON format:\n"
                "{\n"
                '  "event_type": "LOGIN" | "LOGOUT" | "UNKNOWN",\n'
                '  "date": "YYYY-MM-DD",\n'
                '  "time": "HH:MM:SS" (24-hour format),\n'
                '  "location": "Address or locality stamped on the image",\n'
                '  "latitude": null or float,\n'
                '  "longitude": null or float,\n'
                '  "confidence": float between 0.0 and 1.0\n'
                "}\n"
                f"Accompanying message caption: '{caption}'\n"
                "Return ONLY pure JSON without markdown code fences."
            )

            response = client.models.generate_content(
                model="gemini-3.8-flash",
                contents=[prompt, img]
            )

            content = response.text.strip()
            # Clean possible markdown formatting
            if content.startswith("```json"):
                content = content[7:]
            if content.startswith("```"):
                content = content[3:]
            if content.endswith("```"):
                content = content[:-3]
            data = json.loads(content.strip())

            return OCRExtractionResult(
                event_type=data.get("event_type", "UNKNOWN"),
                date_str=data.get("date"),
                time_str=data.get("time"),
                location_text=data.get("location"),
                latitude=data.get("latitude"),
                longitude=data.get("longitude"),
                ocr_confidence=float(data.get("confidence", 0.9)),
                ocr_verified=True,
                raw_text=json.dumps(data)
            )
        except Exception as e:
            logger.error(f"Gemini Vision extraction error: {e}")
            return None

    async def _extract_with_openai(self, image_path: str, caption: str) -> Optional[OCRExtractionResult]:
        """
        Uses OpenAI GPT-4o-mini Vision to inspect Timestamp Camera watermarks.
        """
        try:
            import base64
            from openai import AsyncOpenAI

            client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
            
            with open(image_path, "rb") as image_file:
                base64_image = base64.b64encode(image_file.read()).decode("utf-8")

            system_prompt = (
                "You are an automated OCR data extractor for Timestamp Camera attendance photos. "
                "Extract date, time (24-hr), location address, and whether it represents LOGIN or LOGOUT. "
                "Respond strictly in JSON format with keys: event_type, date (YYYY-MM-DD), time (HH:MM:SS), location, confidence."
            )

            response = await client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": system_prompt},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": f"Caption: {caption}"},
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:image/jpeg;base64,{base64_image}"}
                            }
                        ]
                    }
                ],
                response_format={"type": "json_object"}
            )

            data = json.loads(response.choices[0].message.content)
            return OCRExtractionResult(
                event_type=data.get("event_type", "UNKNOWN"),
                date_str=data.get("date"),
                time_str=data.get("time"),
                location_text=data.get("location"),
                ocr_confidence=float(data.get("confidence", 0.9)),
                ocr_verified=True,
                raw_text=json.dumps(data)
            )
        except Exception as e:
            logger.error(f"OpenAI Vision extraction error: {e}")
            return None

    def _extract_with_tesseract(self, image_path: str, caption: str) -> Optional[OCRExtractionResult]:
        """
        Local fallback using pytesseract and regex for date, time, and location detection.
        """
        try:
            import pytesseract
            from PIL import Image

            img = Image.open(image_path)
            raw_text = pytesseract.image_to_string(img)
            
            extracted_date, extracted_time, location_snippet = self._parse_watermark_text(raw_text)
            event_type = self._detect_event_type(caption + " " + raw_text)

            if extracted_date and extracted_time:
                return OCRExtractionResult(
                    event_type=event_type,
                    date_str=extracted_date,
                    time_str=extracted_time,
                    location_text=location_snippet,
                    ocr_confidence=0.8,
                    ocr_verified=True,
                    raw_text=raw_text
                )
            return None
        except Exception as e:
            logger.error(f"Tesseract OCR extraction error: {e}")
            return None

    def _parse_watermark_text(self, text: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """
        Applies regex to extract date (YYYY-MM-DD or DD/MM/YYYY), time (HH:MM:SS), and location.
        """
        normalized_date = None
        normalized_time = None
        location_line = None

        # Date Regex: YYYY-MM-DD, DD/MM/YYYY, DD-MM-YYYY, YYYY.MM.DD
        date_pattern = r"\b(\d{4}[-/.](?:0[1-9]|1[0-2])[-/.](?:0[1-9]|[12]\d|3[01])|(?:0[1-9]|[12]\d|3[01])[-/.](?:0[1-9]|1[0-2])[-/.](?:\d{4}|\d{2}))\b"
        date_match = re.search(date_pattern, text)
        if date_match:
            d_str = date_match.group(1).replace("/", "-").replace(".", "-")
            parts = d_str.split("-")
            if len(parts[0]) == 4:
                normalized_date = f"{parts[0]}-{int(parts[1]):02d}-{int(parts[2]):02d}"
            else:
                yr = parts[2] if len(parts[2]) == 4 else f"20{parts[2]}"
                normalized_date = f"{yr}-{int(parts[1]):02d}-{int(parts[0]):02d}"

        # Time Regex: HH:MM:SS or HH:MM with optional AM/PM
        time_pattern = r"\b((?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?:\s?[APap][Mm])?)\b"
        time_match = re.search(time_pattern, text)
        if time_match:
            t_str = time_match.group(1).strip()
            try:
                if "am" in t_str.lower() or "pm" in t_str.lower():
                    # 12-hour format
                    fmt = "%I:%M:%S %p" if ":" in t_str and t_str.count(":") == 2 else "%I:%M %p"
                    parsed_time = datetime.strptime(re.sub(r"\s+", " ", t_str).upper(), fmt).time()
                else:
                    # 24-hour format
                    fmt = "%H:%M:%S" if t_str.count(":") == 2 else "%H:%M"
                    parsed_time = datetime.strptime(t_str, fmt).time()
                normalized_time = parsed_time.strftime("%H:%M:%S")
            except Exception:
                pass

        # Location heuristic: Find lines with keywords like School, Road, Nagar, Pune, Maharashtra, Pin, etc.
        lines = [line.strip() for line in text.split("\n") if line.strip()]
        for line in lines:
            if any(k in line.lower() for k in ["pune", "delhi", "nagar", "road", "school", "street", "lat", "long", "lonikand", "karegaon", "phaltan"]):
                location_line = line
                break

        return normalized_date, normalized_time, location_line


ocr_service = OCRService()
