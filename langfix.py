"""Word-by-word language switching for Piper with an English voice.

Words that aren't English are replaced with [[ Swahili phonemes ]], which Piper reads as-is.
The phonemes come from one of two methods, picked in Settings (tts_crosslang):
  table   Swahili spelling mapped to sounds an English voice knows (SW_SOUNDS)
  espeak  espeak-ng's own Swahili phonemes
  off     no conversion

AURORA_LANG_MODE:
  detect  (default) only non-English words that look Swahili
  global  every word is read with Swahili pronunciation
  off     text is passed through unchanged
"""
import logging
import os
import re
from functools import lru_cache

log = logging.getLogger("aurora.tts")

MODE = os.getenv("AURORA_LANG_MODE", "detect").strip().lower()
# Swahili spelling -> closest sound an English voice knows (two-letter spellings first)
SW_SOUNDS = (
    ("ng'", "ŋ"), ("ch", "tʃ"), ("sh", "ʃ"), ("th", "θ"), ("dh", "ð"), ("gh", "ɡ"), ("kh", "h"),
    ("ng", "ŋɡ"), ("ny", "nj"), ("a", "ɑ"), ("e", "ɛ"), ("i", "i"), ("o", "oʊ"), ("u", "u"),
    ("j", "dʒ"), ("y", "j"), ("r", "ɾ"), ("g", "ɡ"), ("c", "k"), ("q", "k"), ("x", "ks"),
)
WORD_LISTS = ("/usr/share/dict/american-english", "/usr/share/dict/british-english")
SW_PREFIXES = ("nina", "una", "ana", "tuna", "mna", "wana", "nili", "uli", "ali", "tuli",
               "nita", "uta", "ata", "tuta", "ku", "ni")
MIN_STEM = 4  # shortest English stem accepted after a Swahili prefix
METHODS = ("table", "espeak", "off")
# vowel-ending English words the word list lacks
EXTRA_ENGLISH = {"crypto", "repo", "demo", "info", "intro", "backend", "frontend", "ollama", "metadata"}
# spellings Swahili doesn't use: q, x, c without h, y without a following vowel
NOT_SWAHILI = re.compile(r"q|x|c(?!h)|y(?![aeiou])")

# existing [[ ]] blocks (left alone), or a whole word plus any punctuation right after it
TOKEN = re.compile(r"(\[\[.*?\]\])|(?<![\w/\\@.])([A-Za-z]+(?:'[A-Za-z]+)*)(?![\w/\\@]|\.\w)([,.!?;:]*)")


@lru_cache(maxsize=1)
def _words():
    """(ordinary words, proper nouns), both lowercase. Empty if no word list is installed."""
    common, proper = set(), set()
    for path in WORD_LISTS:
        try:
            with open(path, encoding="utf-8") as f:
                for w in map(str.strip, f):
                    # "I'm", "I've" are capitalised in the list but are ordinary words
                    (proper if w[:1].isupper() and "'" not in w else common).add(w.lower())
        except OSError:
            pass
    if not common:
        log.warning("No English word list found; language detection is off")
    return common, proper


def _is_english(word):
    common, proper = _words()
    w = word.lower()
    if w in common or w in EXTRA_ENGLISH or (word[0].isupper() and w in proper):
        return True
    # British spellings, for when only the American list is installed
    variants = [w.replace("our", "or"), w.replace("ise", "ize"), w.replace("isa", "iza"),
                w.replace("yse", "yze")]
    if w.endswith("re"):
        variants.append(w[:-2] + "er")
    return any(v in common for v in variants)


@lru_cache(maxsize=1)
def _espeak():
    from piper.phonemize_espeak import EspeakPhonemizer
    return EspeakPhonemizer()


def _phonemes(lang, word):
    return " ".join("".join(s) for s in _espeak().phonemize(lang, word))


def _swahili(word):
    """Swahili word -> phonemes, with stress on the second-to-last vowel."""
    w = word.lower()
    vowels = [i for i, c in enumerate(w) if c in "aeiou"]
    stress = vowels[-2] if len(vowels) > 1 else (vowels[0] if vowels else -1)
    out, i = "", 0
    while i < len(w):
        spelling, sound = next(((k, p) for k, p in SW_SOUNDS if w.startswith(k, i)), (w[i], w[i]))
        if i == stress:
            sound = "ˈ" + sound + ("" if sound == "oʊ" else "ː")
        out += sound
        i += len(spelling)
    return out.replace("'", "")


def _convert(word, voice_lang, method):
    """Phonemes to use for this word, or None to leave it to the English voice."""
    w = word.lower()

    def swahili(part):
        return _swahili(part) if method == "table" else _phonemes("sw", part)

    if MODE == "global":
        return swahili(w)
    # single letters and acronyms / CamelCase names stay as they are
    if len(w) < 2 or any(c.isupper() for c in word[1:]) or _is_english(word):
        return None
    for p in SW_PREFIXES:                       # mixed word, e.g. nina|print
        stem = w[len(p):]
        if w.startswith(p) and len(stem) >= MIN_STEM and stem in _words()[0]:
            return swahili(p) + _phonemes(voice_lang, stem)
    if w[-1] in "aeiou" and not NOT_SWAHILI.search(w):  # Swahili words end in a vowel
        return swahili(w)
    return None


def apply(text, voice_lang, method="table"):
    """Return text with non-English words swapped for phoneme blocks.

    voice_lang is the espeak voice of the Piper model; non-English voices are left alone.
    """
    if MODE == "off" or method == "off" or not voice_lang.startswith("en") or not _words()[0]:
        return text

    def sub(m):
        if m.group(1):
            return m.group(1)
        word, punct = m.group(2), m.group(3)
        ph = _convert(word, voice_lang, method)
        # punctuation goes inside the block, otherwise Piper drops it
        return m.group(0) if ph is None else f"[[ {ph}{punct} ]]"

    try:
        # join neighbouring blocks: Piper puts a double space (an audible gap) between them
        return TOKEN.sub(sub, text).replace(" ]] [[ ", " ")
    except Exception as e:
        log.warning("Language detection failed (%s); speaking the text unchanged", e)
        return text
