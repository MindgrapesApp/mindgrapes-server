# ABOUTME: Decides whether an entity name is a source-code identifier the owner chose not to remember (#146).
# ABOUTME: Code-shaped tokens only: files, calls, snake/UPPER_SNAKE/lowerCamel names, dotted members; not domains or devices.
import re

_FILE_EXTENSIONS = (
    "py|pyi|ts|tsx|js|jsx|mjs|cjs|swift|mm|m|h|kt|java|rb|go|rs|sql|sh|c|cpp|cs|php"
)
_FILE = re.compile(rf"(?<![\w.])[\w./-]*\w\.(?:{_FILE_EXTENSIONS})(?::\d+)?(?![\w.])")
_CALL = re.compile(r"[A-Za-z_][\w.]*\((?:\)|\.\.\.\)|\w+=)")
_UPPER_SNAKE = re.compile(r"(?<![\w@])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?![\w.])")
_SNAKE = re.compile(r"(?<![\w@.-])[a-z][a-z0-9]*(?:_[A-Za-z0-9]+)+(?![\w.])")
_EMAIL = re.compile(r"\S+@\S+")
# Dotenv files (.env, .env.local, .env.acme-prod) hold config and secrets, not memories.
_DOTENV = re.compile(r"(?<![\w.])\.env(?:\.[\w-]+)*(?![\w.])")
# Capitalised .js names are frameworks and libraries (Node.js, D3.js), not files.
_JS_PRODUCT = re.compile(r"(?<![\w.])[A-Z][\w]*\.js(?![\w.])")
_LOWER_CAMEL = re.compile(r"(?<![\w@./-])[a-z]{2,}[A-Z][a-z]\w*(?!\w)")
_DOTTED = re.compile(r"(?<![\w@./-])[A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*)+(?![\w.])")
_MEMBER = re.compile(r"[a-z_][a-z0-9_]*|[a-z]{2,}[A-Z]\w*")

# A dotted name ending in one of these is a domain or a document, not code.
_NOT_CODE_SUFFIXES = frozenset(
    "com net org io ai app dev co uk us de fr it nl eu me tv info biz gg ly xyz "
    "cloud local lan ca au md markdown txt yml yaml json toml ini cfg env "
    "pdf doc docx xls xlsx ppt pptx csv key pages numbers rtf "
    "jpg jpeg png gif heic webp svg mov mp4 mp3 wav m4a zip html htm".split()
)
# Home Assistant ids (domain.object_id) name the owner's devices and scenes.
_DEVICE_DOMAINS = frozenset(
    "light switch scene automation sensor binary_sensor script input_boolean "
    "climate media_player cover fan lock person zone sun weather camera".split()
)


# People and animals are named by people; their names are never code.
_NEVER_CODE_KINDS = frozenset({"person", "animal"})


def _snake_has_words(token: str) -> bool:
    """IMG_1234 and COVID_19 carry one word plus a number; code names carry two words."""
    return sum(any(c.isalpha() for c in part) for part in token.split("_")) >= 2


def _dotted_is_code(chain: str) -> bool:
    parts = chain.split(".")
    if parts[-1].lower() in _NOT_CODE_SUFFIXES or parts[0] in _DEVICE_DOMAINS:
        return False
    if any("-" in part for part in parts):
        return False
    return all(_MEMBER.fullmatch(part) for part in parts[1:])


def looks_like_source_code(name: str) -> bool:
    """True when ``name`` carries a source-code identifier: a code file, a call, a
    snake_case / UPPER_SNAKE / lowerCamel name, a dotenv file, or a dotted member
    access. Product
    names ("Acme iOS", "Node.js"), domains, email addresses, documents and media
    files, and Home Assistant device ids are not code."""
    if not name:
        return False
    name = _JS_PRODUCT.sub(" ", _EMAIL.sub(" ", name))
    if _FILE.search(name) or _CALL.search(name) or _LOWER_CAMEL.search(name):
        return True
    if _DOTENV.search(name):
        return True
    for rule in (_UPPER_SNAKE, _SNAKE):
        if any(_snake_has_words(m.group()) for m in rule.finditer(name)):
            return True
    return any(_dotted_is_code(match) for match in _DOTTED.findall(name))


def is_code_entity(name: str, kind: str | None) -> bool:
    """looks_like_source_code, except that people and animals are never code."""
    return kind not in _NEVER_CODE_KINDS and looks_like_source_code(name)
