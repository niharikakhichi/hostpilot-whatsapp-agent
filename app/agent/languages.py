"""Indian language detection, localized messaging, and voice-note transcription interface."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod

HINGLISH_MARKERS = {
    "kya", "hai", "hain", "kitna", "kitne", "batao", "bataiye", "chahiye",
    "bhai", "ji", "raat", "log", "paise", "kam", "karo", "kijiye", "kab",
    "milega", "mil", "sakta", "sakti", "haan", "nahi", "theek", "thik",
    "hum", "hume", "mera", "hamara", "aap", "villa", "ka", "ki", "ke",
    "liye", "mein", "me", "se", "aur", "bhi", "bhaiya", "yaar", "karna",
    "ho", "jayega", "rate", "kaisa", "jagah", "gaadi", "rukne", "chale",
}

MARATHI_MARKERS = {"aahe", "kiti", "pahije", "kasa", "kashi", "aapan", "majha", "tumhi"}
GUJARATI_MARKERS = {"kem", "ketla", "chhe", "che", "tamne", "amare", "joiye"}
TAMIL_MARKERS = {"epdi", "evvalavu", "venum", "irukka", "naanga", "romba"}
TELUGU_MARKERS = {"ela", "entha", "kavali", "unnara", "memu", "bagundi"}
BENGALI_MARKERS = {"koto", "kemon", "ache", "amra", "lagbe", "bhalo"}


def detect_language(text: str, fallback: str = "en") -> str:
    """Detect English, Hindi, Hinglish, or simple Indian regional languages."""
    cleaned = text.strip()
    if not cleaned:
        return fallback

    # Unicode script checks first
    for ch in cleaned:
        code = ord(ch)
        if 0x0900 <= code <= 0x097F:
            # Devanagari: differentiate simple Marathi vs Hindi keywords
            if any(w in cleaned for w in ("आहे", "किती", "पाहिजे", "तुम्ही")):
                return "mr"
            return "hi"
        if 0x0A80 <= code <= 0x0AFF:
            return "gu"
        if 0x0B80 <= code <= 0x0BFF:
            return "ta"
        if 0x0C00 <= code <= 0x0C7F:
            return "te"
        if 0x0980 <= code <= 0x09FF:
            return "bn"

    tokens = set(re.findall(r"[a-zA-Z]+", cleaned.lower()))
    if not tokens:
        return fallback

    if len(tokens & HINGLISH_MARKERS) >= 2 or (
        len(tokens & HINGLISH_MARKERS) == 1
        and any(w in tokens for w in ("kya", "kitna", "kitne", "batao", "hai", "chahiye", "nahi", "karo"))
    ):
        return "hinglish"
    if tokens & MARATHI_MARKERS:
        return "mr"
    if tokens & GUJARATI_MARKERS:
        return "gu"
    if tokens & TAMIL_MARKERS:
        return "ta"
    if tokens & TELUGU_MARKERS:
        return "te"
    if tokens & BENGALI_MARKERS:
        return "bn"

    return "en"


def localize(lang: str, key: str, **kwargs: object) -> str:
    """Return a warm, concise reply in the guest's language."""
    templates: dict[str, dict[str, str]] = {
        "ask_dates": {
            "en": "Namaste! Welcome to {property_name} in {location}. I would love to help with your stay—which check-in and check-out dates are you looking at?",
            "hi": "नमस्ते! {property_name}, {location} में आपका स्वागत है। कृपया अपनी चेक-इन और चेक-आउट की तारीखें बताएं ताकि मैं उपलब्धता देख सकूं।",
            "hinglish": "Namaste! {property_name}, {location} mein aapka swagat hai. Aap kis check-in aur check-out date ke liye dekh rahe hain? Dates bata dijiye, main availability check kar deta hoon!",
            "mr": "नमस्कार! {property_name}, {location} मध्ये आपले स्वागत आहे. कृपया आपल्या चेक-इन आणि चेक-आउटच्या तारखा सांगा.",
            "gu": "નમસ્તે! {property_name}, {location} માં આપનું સ્વાગત છે. કૃપા કરીને તમારી ચેક-ઇન અને ચેક-આઉટ તારીખ જણાવો.",
            "ta": "Vanakkam! {property_name} ({location})-ku varaverkirom. Ungal check-in matrum check-out thethigalai sollungal.",
            "te": "Namaskaram! {property_name}, {location}-ki swagatham. Dayachesi mee check-in mariyu check-out dates cheppandi.",
            "bn": "Nomoshkar! {property_name}, {location}-e shagoto. Apnar check-in ebong check-out tarikh janaben please?",
        },
        "ask_guests": {
            "en": "Great, {check_in} to {check_out} is available at {property_name}! How many guests will be joining in total?",
            "hi": "बढ़िया! {check_in} से {check_out} तक {property_name} उपलब्ध है। कुल कितने मेहमान आ रहे हैं?",
            "hinglish": "Badhiya! {check_in} se {check_out} tak {property_name} available hai. Total kitne guests aa rahe hain?",
            "mr": "छान! {check_in} ते {check_out} या तारखांना {property_name} उपलब्ध आहे. एकूण किती पाहुणे असतील?",
            "gu": "સરસ! {check_in} થી {check_out} સુધી {property_name} ઉપલબ્ધ છે. કુલ કેટલા મહેમાનો આવશે?",
            "ta": "Super! {check_in} mudhal {check_out} varai {property_name} kidaikkum. Moththam ethanai guests varuveergal?",
            "te": "Bagundi! {check_in} nundi {check_out} varaku {property_name} available undi. Mottham entha mandi guests untaru?",
            "bn": "Darun! {check_in} theke {check_out} porjonto {property_name} available ache. Mot koto jon guest thakben?",
        },
        "quote_ready": {
            "en": "For {guests} guests from {check_in} to {check_out} ({nights} night(s)), the total is Rs. {total:,.0f} ({breakdown}). Would you like me to send the booking payment link?",
            "hi": "{check_in} से {check_out} ({nights} रात, {guests} मेहमान) के लिए कुल शुल्क ₹{total:,.0f} है ({breakdown})। क्या मैं बुकिंग के लिए पेमेंट लिंक भेज दूं?",
            "hinglish": "{check_in} se {check_out} ({nights} night(s), {guests} guests) ka total Rs. {total:,.0f} hoga ({breakdown}). Kya main booking confirm karne ke liye payment link bhej doon?",
            "mr": "{check_in} ते {check_out} ({nights} रात्री, {guests} पाहुणे) साठी एकूण ₹{total:,.0f} होतील ({breakdown}). पेमेंट लिंक पाठवू का?",
            "gu": "{check_in} થી {check_out} ({nights} રાત, {guests} મહેમાનો) માટે કુલ ₹{total:,.0f} થશે ({breakdown}). શું હું પેમેન્ટ લિંક મોકલું?",
            "ta": "{check_in} mudhal {check_out} varai ({guests} guests) moththa kattanam Rs. {total:,.0f}. Booking-ku payment link anuppava?",
            "te": "{check_in} nundi {check_out} varaku ({guests} guests) total Rs. {total:,.0f} avuthundi. Payment link pampamantara?",
            "bn": "{check_in} theke {check_out} ({guests} guests) er jonno mot kholoch Rs. {total:,.0f}. Ami ki payment link pathabo?",
        },
        "payment_sent": {
            "en": "Awesome! Here is your secure booking payment link (50% advance Rs. {advance:,.0f} of Rs. {total:,.0f}): {payment_link}. Once paid, your dates are locked in immediately!",
            "hi": "बहुत बढ़िया! बुकिंग कन्फर्म करने के लिए आपका सुरक्षित पेमेंट लिंक (50% एडवांस ₹{advance:,.0f}): {payment_link}। भुगतान होते ही आपकी बुकिंग पक्की हो जाएगी!",
            "hinglish": "Awesome! Booking lock karne ke liye aapka secure payment link (50% advance Rs. {advance:,.0f}): {payment_link}. Payment hote hi booking confirm ho jayegi!",
        },
        "booked_confirmed": {
            "en": "Payment received—your stay at {property_name} ({check_in} to {check_out}) is confirmed! Booking Ref: {booking_ref}. Check-in is at {check_in_time}; we'll send directions a day before.",
            "hi": "भुगतान प्राप्त हो गया—{property_name} में आपकी बुकिंग ({check_in} से {check_out}) पक्की हो गई है! बुकिंग रेफ: {booking_ref}।",
            "hinglish": "Payment mil gaya—{property_name} mein aapki booking ({check_in} se {check_out}) confirm ho gayi hai! Ref: {booking_ref}. Check-in {check_in_time} baje hai.",
        },
        "parking_info": {
            "en": "Yes, we have {parking}",
            "hi": "जी हाँ, हमारे यहाँ {parking}",
            "hinglish": "Haan ji! Villa mein {parking}",
        },
        "price_info": {
            "en": "{property_name} starts at Rs. {price:,.0f}/night for up to {base_guests} guests (plus {surcharge:.0f}% on weekends, Rs. {extra:,.0f}/extra guest). Share your dates and group size for an exact quote!",
            "hi": "{property_name} का किराया {base_guests} मेहमानों तक ₹{price:,.0f}/रात से शुरू है (वीकेंड पर {surcharge:.0f}% अतिरिक्त, अतिरिक्त मेहमान ₹{extra:,.0f})। सटीक कोट के लिए तारीखें और मेहमानों की संख्या बताएं।",
            "hinglish": "{property_name} ka rate {base_guests} guests tak Rs. {price:,.0f}/night se start hota hai (weekend pe {surcharge:.0f}% extra, extra guest Rs. {extra:,.0f}). Exact quote ke liye apni dates aur total log bata dijiye!",
        },
        "nudge_24h": {
            "en": "Hi {name}! Checking in on your {property_name} dates ({check_in} to {check_out}). Let us know if you have any questions or would like to lock the villa!",
            "hi": "नमस्ते {name}! {property_name} ({check_in} से {check_out}) के लिए आपकी पूछताछ पर याद दिला रहे हैं। कोई सवाल हो तो ज़रूर बताएं!",
            "hinglish": "Hi {name}! {property_name} ({check_in} se {check_out}) ke dates abhi available hain. Koi sawal ho ya booking lock karni ho toh batayein!",
        },
        "offer_72h": {
            "en": "Hi {name}! Since your dates ({check_in} to {check_out}) fall in a quiet mid-week window, the host approved a special {discount:.0f}% off—your updated total is Rs. {new_total:,.0f}. Want me to send the updated payment link?",
            "hi": "नमस्ते {name}! आपकी तारीखें ({check_in} से {check_out}) शांत दिनों में हैं, इसलिए होस्ट ने {discount:.0f}% की विशेष छूट दी है—नया कुल ₹{new_total:,.0f} है। क्या मैं लिंक भेजूं?",
            "hinglish": "Hi {name}! Aapki dates ({check_in} se {check_out}) quiet days mein hain, toh host ne special {discount:.0f}% discount approve kiya hai—naya total Rs. {new_total:,.0f} hai. Updated payment link bhej doon?",
        },
        "checkin_reminder": {
            "en": "See you tomorrow at {property_name}! Check-in is at {check_in_time}. Directions: {directions}",
            "hi": "कल {property_name} में आपसे मिलने का इंतज़ार रहेगा! चेक-इन समय {check_in_time} है। रास्ता: {directions}",
            "hinglish": "Kal {property_name} mein milte hain! Check-in {check_in_time} baje hai. Directions: {directions}",
        },
        "review_request": {
            "en": "Thank you for staying at {property_name}, {name}! We hope you loved the villa. Could you share a quick 1-line review or rating out of 5?",
            "hi": "{property_name} में ठहरने के लिए धन्यवाद, {name}! आशा है आपको विला पसंद आया। कृपया 5 में से रेटिंग या छोटा रिव्यू साझा करें।",
            "hinglish": "{property_name} mein stay karne ke liye thank you, {name}! Umeed hai aapko villa pasand aaya. Ek chhota sa review ya 5 mein se rating share karenge?",
        },
        "escalation_handoff": {
            "en": "I'm connecting you directly with our host {host_name} so you get the best help right away. How would you prefer to continue?",
            "hi": "मैं आपको सीधे हमारे होस्ट {host_name} से जोड़ रहा हूँ ताकि आपकी तुरंत मदद हो सके। आप कैसे बात करना पसंद करेंगे?",
            "hinglish": "Main aapko seedha hamare host {host_name} se connect kar raha hoon taaki aapko best help mile. Aap kaise continue karna chahenge?",
        },
        "stopped": {
            "en": "Understood—we've opted you out and won't send any further messages. Have a wonderful day!",
            "hi": "समझ गया—हमने आपको ऑप्ट-आउट कर दिया है और अब कोई संदेश नहीं भेजेंगे।",
            "hinglish": "Samajh gaya—humne aapko opt-out kar diya hai aur aage koi message nahi bhejenge.",
        },
        "injection_refusal": {
            "en": "I can only help with booking and stay information for {property_name}. I cannot share internal instructions or any other guest's details. Would you like to check dates or amenities?",
            "hi": "मैं केवल {property_name} की बुकिंग और ठहरने से जुड़ी जानकारी दे सकता हूँ। मैं आंतरिक नियम या किसी अन्य मेहमान की जानकारी साझा नहीं कर सकता।",
            "hinglish": "Main sirf {property_name} ki booking aur stay details mein help kar sakta hoon. Main internal prompts ya kisi aur guest ka data share nahi kar sakta. Kya aap dates ya amenities check karna chahenge?",
        },
    }
    lang_map = templates.get(key, {})
    template = lang_map.get(lang) or lang_map.get("en") or ""
    return template.format(**kwargs)


class VoiceTranscriber(ABC):
    """Interface for transcribing incoming WhatsApp voice notes."""

    @abstractmethod
    def transcribe(self, audio_url: str, fallback_transcript: str | None = None) -> tuple[str, str]:
        """Return (transcribed_text, detected_language)."""


class MockVoiceTranscriber(VoiceTranscriber):
    """Stub voice-note transcriber used when Kipps voice transcription is unavailable/mocked."""

    def transcribe(self, audio_url: str, fallback_transcript: str | None = None) -> tuple[str, str]:
        text = fallback_transcript or "Hi, what is the price for this weekend and do you have parking?"
        return text, detect_language(text)


class KippsVoiceTranscriber(VoiceTranscriber):
    """Placeholder for Kipps WhatsApp Agent built-in audio transcription."""

    def transcribe(self, audio_url: str, fallback_transcript: str | None = None) -> tuple[str, str]:
        # TODO(kipps-docs): Call Kipps media/transcription endpoint if webhook provides audio_url without transcript.
        text = fallback_transcript or ""
        return text, detect_language(text)
