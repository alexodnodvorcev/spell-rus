#!/usr/bin/env python3
"""
Russian spelling checker for LaTeX and Typst sources.

The checker is intentionally conservative.  It reports uncertain cases
(abbreviations, proper nouns, hyphenated compounds, technical neologisms) as
``info``/``minor`` and only reacts to distinct lowercase words that look like
real typos, i.e. are one edit away from a dictionary form.  Up to 4 such words
are ignored, 5..10 mark the job as a warning (exit 66), more than 10 fail it.
The issues are always written to the report.

Exit codes:
    0 -- no major issues found (or fewer than the warning threshold)
    66 -- 5..10 distinct suspicious words: the job is marked as a warning
    1 -- more than 10 distinct suspicious words
    2 -- internal error (dictionary cannot be loaded, file cannot be read, ...)

Copyright (c) 2024 Alexander Kostritsky
License: MIT
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Set


# ---------------------------------------------------------------------------
# Tokenisation
# ---------------------------------------------------------------------------

# Only Cyrillic words are checked.  Latin words, identifiers and numbers are
# deliberately skipped: they are the main source of false positives in
# technical LaTeX/Typst documents.
WORD_RE = re.compile(r"[А-Яа-яЁё]+(?:[-‑][А-Яа-яЁё]+)*")

# A document is allowed to contain a few words that are not in the dictionary
# (terms, names, neologisms) without turning the CI job red.  The issues are
# still written to the report; only the exit code is relaxed.
DEFAULT_MAX_MAJOR_WORDS = 10

# At or above this number of distinct suspicious words the job is marked as a
# warning (exit code 66) instead of passing silently.
DEFAULT_WARN_MAJOR_WORDS = 5

# Parts of hyphenated words that are not independent dictionary words.
# They should not turn a compound such as "кто-нибудь" into an error.
HYPHEN_PARTICLES = {
    "нибудь", "либо", "таки", "кое", "ка",
    "пол", "полу", "сверх", "около", "противо", "внутри", "между",
    "много", "обще", "само", "взаимо", "радио", "электро", "фото",
    "видео", "аудио", "медиа", "интернет", "веб", "онлайн", "офлайн",
}


@dataclass(frozen=True)
class Token:
    text: str
    line: int
    column: int
    start: int
    end: int
    followed_by_dot: bool


@dataclass(frozen=True)
class Issue:
    token: Token
    severity: str
    description: str


def normalize(word: str) -> str:
    """Case-fold and unify ё/е for dictionary/ignore-list comparisons."""
    return word.lower().replace("ё", "е")


def split_hyphen(word: str) -> List[str]:
    return [part for part in re.split(r"[-‑]", word) if part]


def ignored_lines(text: str) -> Set[int]:
    """
    Lines disabled by an inline directive.

    LaTeX:  % spell:ignore       (skip this line)
            % spell:ignore-next  (skip this and the next line)
    Typst:  // spell:ignore
            // spell:ignore-next
    """
    ignored: Set[int] = set()
    for number, line in enumerate(text.split("\n"), 1):
        low = line.lower()
        if not re.search(r"(?:%|//)\s*spell:ignore(?:-next)?\b", low):
            continue
        ignored.add(number)
        if re.search(r"(?:%|//)\s*spell:ignore-next\b", low):
            ignored.add(number + 1)
    return ignored


def extract_tokens(masked_text: str, ignored: Iterable[int]) -> List[Token]:
    """Extract Cyrillic words together with their source positions."""
    ignored = set(ignored)
    tokens: List[Token] = []
    offset = 0

    for line_number, line in enumerate(masked_text.split("\n"), 1):
        if line_number not in ignored:
            for match in WORD_RE.finditer(line):
                word = match.group()
                if len(word) < 2:
                    continue

                # Ordinal suffixes: 1-го, 2-е, 10-х, ...
                if (
                    match.start() >= 2
                    and line[match.start() - 1] in "-‑"
                    and line[match.start() - 2].isdigit()
                ):
                    continue

                start = offset + match.start()
                end = offset + match.end()
                after = masked_text[end:end + 1]
                tokens.append(
                    Token(
                        text=word,
                        line=line_number,
                        column=match.start() + 1,
                        start=start,
                        end=end,
                        followed_by_dot=(after == "."),
                    )
                )

        offset += len(line) + 1

    return tokens


# ---------------------------------------------------------------------------
# Markup masking
# ---------------------------------------------------------------------------

class Masker:
    """Replace markup with spaces while preserving line/column positions."""

    def __init__(self, text: str):
        self.chars = list(text)

    @property
    def text(self) -> str:
        return "".join(self.chars)

    def blank(self, start: int, end: int) -> None:
        for index in range(max(0, start), min(len(self.chars), end)):
            if self.chars[index] not in "\r\n":
                self.chars[index] = " "

    def apply(self, pattern: str, flags: int = 0) -> None:
        for match in re.finditer(pattern, self.text, flags):
            self.blank(match.start(), match.end())


# One level of nested braces is enough for commands such as \hypersetup.
_BRACED = r"\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}"

# Commands whose arguments are identifiers/URLs/code, not running text.
# Longer alternatives must come before their prefixes (inputminted before
# input, glspl before gls, refstepcounter before ref, ...), otherwise the
# prefix matches first and the rest of the command leaks into the text.
_ID_COMMANDS = (
    r"\\(?:refstepcounter|label|ref|eqref|pageref|autoref|cref|Cref|vref|nameref|"
    r"[Cc]ite[a-zA-Z]*|bibitem|url|path|"
    r"includegraphics|includesvg|includepdf|"
    r"inputminted|input|includeonly|include|subfile|import|subimport|"
    r"bibliography|bibliographystyle|addbibresource|"
    r"usepackage|documentclass|"
    r"newcommand|renewcommand|providecommand|DeclareRobustCommand|"
    r"NewDocumentCommand|RenewDocumentCommand|ProvideDocumentCommand|"
    r"DeclareDocumentCommand|newenvironment|renewenvironment|"
    r"DeclareMathOperator|"
    r"def|let|graphicspath|hypersetup|index|glossary|nocite|"
    r"lstinputlisting|verbatiminput|VerbatimInput|"
    r"captionsetup|geometry|setlength|addtolength|newlength|"
    r"setcounter|addtocounter|newcounter|stepcounter|"
    r"newsavebox|sbox|savebox|usebox|patchcmd|"
    r"glsentryname|Glsentryname|glspl|Glspl|gls|Gls|"
    r"acrshort|acrlong|acrfull|Acrshort|Acrlong|Acrfull|"
    r"acs|acl|acf|acp|acsp|aclp|acfp|Acs|Acl|Acf|ac|Ac)"
    r"\*?\s*"
    r"(?:(?:\[[^\]]*\]|" + _BRACED + r")\s*)*"
)


def mask_urls(masker: Masker) -> None:
    """Mask bare URLs before comment detection (https:// contains //)."""
    masker.apply(r"(?:https?|ftp)://[^\s<>()\[\]{}]+")
    masker.apply(r"mailto:[^\s<>()\[\]{}]+")


def mask_latex(text: str) -> str:
    masker = Masker(text)

    mask_urls(masker)

    # Verbatim-like environments: their contents must not be checked.
    masker.apply(
        r"\\begin\{(?P<env>verbatim\*?|Verbatim|lstlisting|minted|comment|code|alltt|"
        r"filecontents\*?|luacode\*?|pythoncode|pycode|javascript|js|html|xml|sql|bash|sh|console)\}"
        r".*?"
        r"\\end\{(?P=env)\}",
        re.DOTALL,
    )

    # Commented-out blocks: \iffalse ... \fi and \if0 ... \fi.
    masker.apply(r"\\iffalse\b.*?\\fi\b", re.DOTALL)
    masker.apply(r"\\if0\b.*?\\fi\b", re.DOTALL)

    # Inline verbatim: \verb|...|, \lstinline|...|, \mintinline{lang}|...|,
    # \mint{lang}|...|.
    masker.apply(r"\\verb\*?(?P<delim>[^A-Za-z\s])(?P<body>.*?)(?P=delim)")
    masker.apply(
        r"\\lstinline\s*(?:\[[^\]]*\])?\s*(?P<delim>[^A-Za-z\s])(?P<body>.*?)(?P=delim)"
    )
    masker.apply(
        r"\\mintinline\s*(?:\[[^\]]*\])?\s*\{[^{}]*\}\s*"
        r"(?P<delim>[^A-Za-z\s])(?P<body>.*?)(?P=delim)"
    )
    masker.apply(
        r"\\mint\s*(?:\[[^\]]*\])?\s*\{[^{}]*\}\s*"
        r"(?P<delim>[^A-Za-z\s])(?P<body>.*?)(?P=delim)"
    )

    # Math environments.
    math_envs = (
        r"equation|align|gather|multline|eqnarray|displaymath|math|split|"
        r"cases|matrix|pmatrix|bmatrix|vmatrix|Vmatrix|array|aligned|"
        r"gathered|subequations"
    )
    masker.apply(
        rf"\\begin\{{(?P<env>{math_envs})\*?\}}.*?\\end\{{(?P=env)\*?\}}",
        re.DOTALL,
    )

    # Display and inline math.
    masker.apply(r"\$\$.*?\$\$", re.DOTALL)
    masker.apply(r"\\\[.*?\\\]", re.DOTALL)
    masker.apply(r"\\\(.*?\\\)", re.DOTALL)
    masker.apply(r"(?<!\\)\$(?!\$)[^$\n]*?(?<!\\)\$")

    # Comments.
    masker.apply(r"(?<!\\)%[^\n]*")

    # \href{url}{text}: drop the URL, keep the visible text.
    masker.apply(r"\\href\s*(?:\[[^\]]*\])?\s*\{[^}]*\}")

    # The same idea for links whose first argument is a label/key.
    masker.apply(r"\\hyperref\s*(?:\[[^\]]*\])?")
    masker.apply(r"\\(?:hyperlink|hypertarget|glslink)\s*\{[^{}]*\}")

    # Commands with identifier/code arguments.
    masker.apply(_ID_COMMANDS)

    # Remaining command names: \section, \textbf, \begin, ... .  Their
    # brace arguments stay and are checked as ordinary text.
    masker.apply(r"\\[A-Za-z@]+\*?")

    return masker.text


def mask_typst(text: str) -> str:
    masker = Masker(text)

    mask_urls(masker)

    # Raw blocks and inline code.
    masker.apply(r"```.*?```", re.DOTALL)
    masker.apply(r"`[^`\n]*`")

    # Comments.
    masker.apply(r"/\*.*?\*/", re.DOTALL)
    masker.apply(r"//[^\n]*")

    # File paths and URLs inside strings are not prose.
    masker.apply(
        r'"[^"\n]*(?:https?://|\.(?:png|jpe?g|pdf|svg|typ|bib|json|ya?ml|csv|toml|txt))[^"\n]*"',
        re.IGNORECASE,
    )

    # Math.
    masker.apply(r"\$\$.*?\$\$", re.DOTALL)
    masker.apply(r"\$[^$\n]*\$")

    # Definitions and imports are code: variable names and paths should not
    # be checked as prose.  (#show is intentionally not masked: it can
    # contain visible text in content blocks.)
    masker.apply(r"#(?:let|set|import|include)\b[^\n]*")

    # Labels, references and code expressions.
    masker.apply(r"<[^>\n]*>")
    masker.apply(r"@[A-Za-zА-Яа-яЁё0-9_:\-\.]+")
    masker.apply(r"#\{[^{}]*\}")
    masker.apply(r"#\([^()\n]*\)")
    masker.apply(r"#[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_\-\.]*")

    # HTML-like tags occasionally used in Typst documents.
    masker.apply(r"</?[A-Za-z][^>\n]*>")

    return masker.text


def mask_source(text: str, is_typst: bool) -> str:
    return mask_typst(text) if is_typst else mask_latex(text)


# ---------------------------------------------------------------------------
# Dictionaries
# ---------------------------------------------------------------------------

def load_word_list(path: Optional[str], *, required: bool = False) -> Set[str]:
    """Load a list of words/terms.  ``#`` starts a comment."""
    words: Set[str] = set()
    if not path:
        return words

    file_path = Path(path)
    if not file_path.exists():
        if required:
            raise FileNotFoundError(path)
        return words

    with file_path.open("r", encoding="utf-8-sig", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.split("#", 1)[0].strip()
            if not line:
                continue
            for word in WORD_RE.findall(line):
                words.add(normalize(word))
    return words


def load_dictionary(path: Optional[str]):
    try:
        from spylls.hunspell import Dictionary
    except Exception as exc:  # pragma: no cover - depends on environment
        raise RuntimeError(
            "spylls is not installed; install it with 'pip install spylls'"
        ) from exc

    try:
        if path:
            return Dictionary.from_zip(str(path))
        return Dictionary.from_system("ru_RU")
    except Exception as exc:
        raise RuntimeError(f"cannot load Russian dictionary: {exc}") from exc


class SpellChecker:
    def __init__(
        self,
        dictionary,
        global_words: Set[str],
        project_ignore: Set[str],
    ):
        self.dictionary = dictionary
        self.global_words = global_words
        self.project_ignore = project_ignore

        # All dictionary stems/forms.  Used for fast typo detection: a
        # lowercase unknown word is considered a typo only if it is one edit
        # away from one of these forms.  Only lowercase dictionary entries are
        # kept: proper nouns (Джон, Джой, ...) would otherwise make short
        # technical terms look like typos.
        raw_words = getattr(getattr(dictionary, "dic", None), "words", None) or []
        self.stems: Set[str] = {
            normalize(stem)
            for word in raw_words
            if (stem := getattr(word, "stem", "") or "") and stem[0].islower()
        }

    def _dictionary_has(self, word: str) -> bool:
        # Fast path: the .dic file already contains hundreds of thousands of
        # inflected forms, so most lookups never reach the slow affix engine.
        if normalize(word) in self.stems:
            return True

        candidates = {word, word.lower(), word.capitalize()}
        if word.isupper():
            candidates.add(word.lower())
        for candidate in candidates:
            try:
                if self.dictionary.lookup(candidate):
                    return True
            except Exception:
                continue
        return False

    @lru_cache(maxsize=None)
    def known(self, word: str) -> bool:
        if not word:
            return False
        if self._dictionary_has(word):
            return True

        # Russian texts often omit ё.  Accept both spellings when one of
        # them is present in the dictionary.
        variants: Set[str] = set()
        if "ё" in word:
            variants.add(word.replace("ё", "е"))
        elif "е" in word:
            variants.add(word.replace("е", "ё"))

        return any(
            variant != word and self._dictionary_has(variant)
            for variant in variants
        )

    def part_known(self, part: str) -> bool:
        normalized = normalize(part)
        if normalized in self.project_ignore:
            return True
        if normalized in self.global_words:
            return True
        if normalized in HYPHEN_PARTICLES:
            return True
        return self.known(part)

    def token_known(self, word: str) -> bool:
        if self.known(word):
            return True
        parts = split_hyphen(word)
        if len(parts) > 1:
            return all(self.part_known(part) for part in parts)
        return False

    @lru_cache(maxsize=None)
    def has_one_edit_neighbor(self, word: str) -> bool:
        """Return True if a dictionary form is one edit away from ``word``."""
        word = normalize(word)
        if not word or not self.stems:
            return False

        # ё is normalised to е in self.stems, so it is not in the alphabet.
        alphabet = "абвгдежзийклмнопрстуфхцчшщъыьэюя"

        # One character deleted.
        for index in range(len(word)):
            candidate = word[:index] + word[index + 1:]
            if len(candidate) >= 5 and candidate in self.stems:
                return True

        # One character substituted.
        for index, original in enumerate(word):
            for replacement in alphabet:
                if replacement == original:
                    continue
                candidate = word[:index] + replacement + word[index + 1:]
                if candidate in self.stems:
                    return True

        # One character inserted.
        for index in range(len(word) + 1):
            for inserted in alphabet:
                candidate = word[:index] + inserted + word[index:]
                if candidate in self.stems:
                    return True

        # Two adjacent characters swapped.
        for index in range(len(word) - 1):
            candidate = (
                word[:index]
                + word[index + 1]
                + word[index]
                + word[index + 2:]
            )
            if candidate != word and candidate in self.stems:
                return True

        return False

    def likely_typo(self, word: str) -> bool:
        """
        A lowercase unknown word is treated as a real typo only when it is
        one edit away from a dictionary form.  Longer/technical neologisms
        (``пайплайн``, ``эмбеддинг``, ...) are reported as minor instead of
        failing the pipeline.
        """
        normalized = normalize(word)
        if "-" in normalized or "‑" in normalized:
            return False
        if not normalized.islower():
            return False
        if not 6 <= len(normalized) <= 16:
            return False
        return self.has_one_edit_neighbor(normalized)


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

def classify(token: Token, checker: SpellChecker) -> Optional[Issue]:
    word = token.text
    normalized = normalize(word)

    # A repository-specific ignore file wins over everything.
    if normalized in checker.project_ignore:
        return None

    # Terms from the shared dictionary are reported, but never fail the job.
    if normalized in checker.global_words:
        return Issue(
            token,
            "info",
            f"Spelling: '{word}' is in the project dictionary",
        )

    if checker.token_known(word):
        return None

    parts = split_hyphen(word)
    if len(parts) > 1:
        unknown = [part for part in parts if not checker.part_known(part)]
        if not unknown:
            return None
        return Issue(
            token,
            "minor",
            "Spelling: hyphenated word '{}' contains unknown part(s): {}".format(
                word, ", ".join(unknown)
            ),
        )

    # Short words followed by a dot are usually abbreviations (рис., табл.).
    if token.followed_by_dot and len(word) <= 5:
        return Issue(
            token,
            "info",
            f"Spelling: possible abbreviation '{word}.' not found in dictionary",
        )

    # All-caps tokens are abbreviations or names (ВМК, НГТУ, ...).
    if word.isupper():
        return Issue(
            token,
            "info",
            f"Spelling: abbreviation or proper noun '{word}' not found in dictionary",
        )

    # Capitalised unknown words are most often proper nouns or the first word
    # of a sentence.  Do not fail the pipeline for them.
    if word[0].isupper():
        return Issue(
            token,
            "minor",
            f"Spelling: possible proper noun '{word}' not found in dictionary",
        )

    # A lowercase unknown word fails the job only when it looks like a real
    # typo, i.e. it is one edit away from a dictionary word.  Unknown
    # technical terms/neologisms are reported as minor.
    if checker.likely_typo(word):
        return Issue(
            token,
            "major",
            f"Spelling error: '{word}' not found in dictionary",
        )

    return Issue(
        token,
        "minor",
        f"Spelling: '{word}' not found in dictionary (possible technical term)",
    )


def issue_to_dict(issue: Issue, path: str) -> dict:
    token = issue.token
    fingerprint = hashlib.sha1(
        f"{path}:{token.line}:{token.column}:{token.text}".encode("utf-8")
    ).hexdigest()

    return {
        "type": "issue",
        "check_name": "spelling",
        "description": issue.description,
        "categories": ["Style"],
        "severity": issue.severity,
        "location": {
            "path": path,
            "lines": {
                "begin": token.line,
                "end": token.line,
            },
            "positions": {
                "begin": {
                    "line": token.line,
                    "column": token.column,
                },
                "end": {
                    "line": token.line,
                    "column": token.column + len(token.text),
                },
            },
        },
        "fingerprint": fingerprint,
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def read_text(path: str) -> str:
    data = Path(path).read_bytes()
    text = data.decode("utf-8-sig", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def display_path(path: str, root: str) -> str:
    try:
        relative = os.path.relpath(os.path.abspath(path), os.path.abspath(root))
    except ValueError:
        relative = path
    relative = relative.replace("\\", "/")
    if relative.startswith("./"):
        relative = relative[2:]
    return relative


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check Russian spelling in LaTeX/Typst files.",
    )
    parser.add_argument("files", nargs="*", help="files to check")
    parser.add_argument(
        "--dict-zip",
        "--dictionary",
        dest="dict_zip",
        help="Hunspell dictionary (*.oxt)",
    )
    parser.add_argument(
        "--global-dict",
        "--dict",
        dest="global_dict",
        help="shared list of allowed terms",
    )
    parser.add_argument(
        "--project-ignore",
        action="append",
        default=[],
        help="repository-specific ignore list (may be repeated)",
    )
    parser.add_argument(
        "--root",
        default=".",
        help="repository root used to make report paths relative",
    )
    parser.add_argument(
        "--output",
        help="write the Code Quality JSON to this file instead of stdout",
    )
    parser.add_argument(
        "--max-major-words",
        type=int,
        default=DEFAULT_MAX_MAJOR_WORDS,
        metavar="N",
        help=(
            "fail when there are more than N distinct words that look like typos "
            f"(default: {DEFAULT_MAX_MAJOR_WORDS}); issues are still reported"
        ),
    )
    parser.add_argument(
        "--warn-major-words",
        type=int,
        default=DEFAULT_WARN_MAJOR_WORDS,
        metavar="N",
        help=(
            "mark the job as a warning (exit 66) when there are at least N "
            f"distinct words that look like typos (default: {DEFAULT_WARN_MAJOR_WORDS})"
        ),
    )
    return parser


def legacy_namespace(argv: Sequence[str]) -> argparse.Namespace:
    """Support the old positional CLI: file dictionary [word-list]."""
    return argparse.Namespace(
        files=[argv[0]],
        dict_zip=argv[1] if len(argv) > 1 else None,
        global_dict=argv[2] if len(argv) > 2 else None,
        project_ignore=[],
        root=".",
        output=None,
        max_major_words=DEFAULT_MAX_MAJOR_WORDS,
        warn_major_words=DEFAULT_WARN_MAJOR_WORDS,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    # Make output deterministic regardless of the runner locale (Windows
    # console, POSIX, etc.).
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    argv = list(sys.argv[1:] if argv is None else argv)

    if argv and not argv[0].startswith("-"):
        args = legacy_namespace(argv)
    else:
        args = build_parser().parse_args(argv)

    if not args.files:
        print(
            "Usage: spell-check.py [options] FILE [FILE ...]",
            file=sys.stderr,
        )
        return 2

    try:
        dictionary = load_dictionary(args.dict_zip)
        global_words = load_word_list(args.global_dict, required=bool(args.global_dict))
        project_ignore: Set[str] = set()
        for ignore_path in args.project_ignore:
            project_ignore |= load_word_list(ignore_path)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    checker = SpellChecker(dictionary, global_words, project_ignore)
    issues: List[dict] = []
    major_words: Set[str] = set()
    files_checked = 0
    words_checked = 0

    for file_path in args.files:
        try:
            text = read_text(file_path)
        except OSError as exc:
            print(f"Error: cannot read '{file_path}': {exc}", file=sys.stderr)
            return 2

        if not text.strip():
            continue

        files_checked += 1
        masked = mask_source(text, is_typst=file_path.lower().endswith(".typ"))
        tokens = extract_tokens(masked, ignored_lines(text))
        words_checked += len(tokens)

        report_path = display_path(file_path, args.root)
        for token in tokens:
            issue = classify(token, checker)
            if issue is not None:
                if issue.severity == "major":
                    major_words.add(normalize(token.text))
                issues.append(issue_to_dict(issue, report_path))

    major = sum(1 for issue in issues if issue["severity"] == "major")
    minor = sum(1 for issue in issues if issue["severity"] == "minor")
    info = sum(1 for issue in issues if issue["severity"] == "info")
    max_major_words = max(0, args.max_major_words)
    warn_major_words = max(0, args.warn_major_words)

    print(
        f"Checked {files_checked} file(s), {words_checked} word(s).",
        file=sys.stderr,
    )
    print(
        f"Major issues: {major} "
        f"(distinct words: {len(major_words)}, warn at: {warn_major_words}, "
        f"fail above: {max_major_words})",
        file=sys.stderr,
    )
    print(f"Minor issues: {minor}", file=sys.stderr)
    print(f"Info issues: {info}", file=sys.stderr)

    payload = json.dumps(issues, ensure_ascii=False, indent=2)
    if args.output:
        try:
            Path(args.output).write_text(payload + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"Error: cannot write '{args.output}': {exc}", file=sys.stderr)
            return 2
    else:
        print(payload)

    if len(major_words) > max_major_words:
        print(
            f"Too many questionable words: {len(major_words)} "
            f"(allowed: {max_major_words}).",
            file=sys.stderr,
        )
        return 1

    # 5..10 distinct suspicious words do not fail the job, but mark it as a
    # warning so that the report is not ignored.
    if len(major_words) >= warn_major_words:
        print(
            f"Questionable words: {len(major_words)} "
            f"(warning threshold: {warn_major_words}) -- job marked as a warning.",
            file=sys.stderr,
        )
        return 66

    # Fewer than warn_major_words distinct suspicious words: the job is green.
    return 0


if __name__ == "__main__":
    sys.exit(main())
