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
_LOWER_CAMEL = re.compile(r"(?<![\w@./-])[a-z]{2,}[A-Z][a-z]\w*(?!\w)")
_DOTTED = re.compile(r"(?<![\w@./-])[A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*)+(?![\w.])")
_MEMBER = re.compile(r"[a-z_][a-z0-9_]*|[a-z]{2,}[A-Z]\w*")

# A dotted name ending in one of these is a domain or a document, not code.
_NOT_CODE_SUFFIXES = frozenset(
    "com net org io ai app dev co uk us de fr it nl eu me tv info biz gg ly xyz "
    "cloud local lan ca au md markdown txt yml yaml json toml ini cfg env".split()
)
# Home Assistant ids (domain.object_id) name the owner's devices and scenes.
_DEVICE_DOMAINS = frozenset(
    "light switch scene automation sensor binary_sensor script input_boolean "
    "climate media_player cover fan lock person zone sun weather camera".split()
)


def _dotted_is_code(chain: str) -> bool:
    parts = chain.split(".")
    if parts[-1].lower() in _NOT_CODE_SUFFIXES or parts[0] in _DEVICE_DOMAINS:
        return False
    if any("-" in part for part in parts):
        return False
    return all(_MEMBER.fullmatch(part) for part in parts[1:])


def looks_like_source_code(name: str) -> bool:
    """True when ``name`` carries a source-code identifier: a code file, a call, a
    snake_case / UPPER_SNAKE / lowerCamel name, or a dotted member access. Product
    names ("Acme iOS"), domains, docs and Home Assistant device ids are not code."""
    if not name:
        return False
    if any(
        rule.search(name) for rule in (_FILE, _CALL, _UPPER_SNAKE, _SNAKE, _LOWER_CAMEL)
    ):
        return True
    return any(_dotted_is_code(match) for match in _DOTTED.findall(name))
