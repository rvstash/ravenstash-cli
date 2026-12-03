"""A small POSIX shell splitter for reading agent commands.

It finds the simple commands in a command line: command lists, pipelines,
subshells, command and process substitutions, leading ``NAME=value``
assignments, redirections, and here-documents. It never expands anything:
a word keeps ``$VAR``, globs, and substitutions as written, and is marked as
not literal so callers can treat it with care.
"""

import re
from dataclasses import dataclass, field


class ShellSyntaxError(ValueError):
    """The command line cannot be split, for example an unterminated quote."""


@dataclass(frozen=True)
class Word:
    """One shell word: its value after quote removal and its source text."""

    text: str
    raw: str
    # No expansion, glob, or substitution: the shell passes *text* unchanged.
    literal: bool = True


@dataclass
class Command:
    """One simple command with its leading assignments."""

    words: list[Word] = field(default_factory=list)
    assignments: list[Word] = field(default_factory=list)
    redirects: int = 0
    # A reserved word such as `if`, `!`, or `{` came before the command.
    reserved: bool = False
    # Redirection targets, such as the file in `< file`.
    targets: list[Word] = field(default_factory=list)
    # Inside a subshell, substitution, or a nested shell string.
    nested: bool = False

    @property
    def argv(self) -> list[str]:
        return [word.text for word in self.words]

    def source(self) -> str:
        return " ".join(word.raw for word in (*self.assignments, *self.words))


@dataclass
class Script:
    commands: list[Command]
    # Control operators between commands: `;`, `&&`, `||`, `|`, `&`, newlines.
    operators: int = 0
    # A subshell, command substitution, or process substitution was found.
    nested: bool = False


_METACHARACTERS = frozenset(" \t\n;&|()<>")
_CONTROL_OPERATORS = ("&&", "||", ";;&", ";;", ";&", "|&", ";", "&", "|")
_REDIRECTION = re.compile(r"\d*(<<<|<<-|<<|<>|<&|>>|>&|>\||<|>)")
_PARAMETER = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-])?")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
# Reserved words, which the shell recognizes only where a command starts. Those
# that open a compound command are followed by the command they run.
_RESERVED = frozenset(
    {"!", "{", "}", "if", "then", "else", "elif", "fi", "do", "done", "while", "until", "esac"}
)
_MAX_DEPTH = 16


def split(text: str) -> Script:
    """Split *text* into simple commands, or raise :class:`ShellSyntaxError`."""
    parser = _Parser(text)
    parser.parse_list(terminator=None, nested=False, depth=0)
    return Script(parser.commands, parser.operators, parser.nested)


def is_assignment(word: Word) -> bool:
    match = _ASSIGNMENT.match(word.raw)
    return match is not None


def assignment_name(word: Word) -> str:
    return word.text.split("=", 1)[0].rstrip("+")


class _Parser:
    def __init__(self, text: str) -> None:
        self.s = text
        self.pos = 0
        self.commands: list[Command] = []
        self.operators = 0
        self.nested = False
        self._heredocs: list[tuple[str, bool]] = []

    # ── command lists ─────────────────────────────────────────────────────────

    def parse_list(self, *, terminator: str | None, nested: bool, depth: int) -> None:
        if depth > _MAX_DEPTH:
            raise ShellSyntaxError("the command is nested too deeply")
        s = self.s
        current = Command(nested=nested)
        while True:
            if self.pos >= len(s):
                if terminator is not None:
                    raise ShellSyntaxError(f"missing `{terminator}`")
                self._finish(current)
                return
            c = s[self.pos]
            if c in " \t":
                self.pos += 1
            elif s.startswith("\\\n", self.pos):
                self.pos += 2
            elif c == "\n":
                self.pos += 1
                self._finish(current)
                current = Command(nested=nested)
                self.operators += 1
                self._read_heredoc_bodies()
            elif c == "#":
                end = s.find("\n", self.pos)
                self.pos = len(s) if end < 0 else end
            elif c == ")" and terminator == ")":
                self.pos += 1
                self._finish(current)
                return
            elif s.startswith("&>", self.pos):
                self.pos += 3 if s.startswith("&>>", self.pos) else 2
                current.redirects += 1
                current.targets.append(self._read_target())
            elif c in ";&|":
                operator = next(op for op in _CONTROL_OPERATORS if s.startswith(op, self.pos))
                self.pos += len(operator)
                self._finish(current)
                current = Command(nested=nested)
                self.operators += 1
            elif s.startswith("((", self.pos) and not current.words:
                # An arithmetic command: `(( i << 2 ))` holds no command.
                self._skip_arithmetic(self.pos + 2)
            elif c == "(":
                # A subshell, or the `()` of a function definition.
                self.pos += 1
                self.nested = True
                self._finish(current)
                current = Command(nested=nested)
                self.parse_list(terminator=")", nested=True, depth=depth + 1)
            elif c == ")":
                # A stray `)`, as in a `case` pattern.
                self.pos += 1
                self._finish(current)
                current = Command(nested=nested)
            elif s.startswith(("<(", ">("), self.pos):
                start = self.pos
                self.pos += 2
                self.nested = True
                self.parse_list(terminator=")", nested=True, depth=depth + 1)
                current.words.append(Word(s[start : self.pos], s[start : self.pos], False))
            elif (match := _REDIRECTION.match(s, self.pos)) is not None:
                self.pos = match.end()
                operator = match.group(1)
                current.redirects += 1
                target = self._read_target(depth)
                current.targets.append(target)
                if operator in {"<<", "<<-"}:
                    self._heredocs.append((target.text, operator == "<<-"))
            else:
                word = self._read_word(depth)
                starts = not current.words and not current.assignments
                if starts and word.raw in _RESERVED:
                    current.reserved = True
                    continue
                if starts and word.raw == "function":
                    # `function NAME { ...; }`: the body's commands follow.
                    current.reserved = True
                    self._skip_blanks()
                    if self.pos < len(s) and s[self.pos] not in _METACHARACTERS:
                        self._read_word(depth)
                    continue
                if starts and word.raw == "[[":
                    # A conditional expression runs nothing; its `(` is not a subshell.
                    self._skip_conditional(depth)
                    current.words.append(Word("[[", "[[ … ]]"))
                    continue
                if not current.words and is_assignment(word):
                    current.assignments.append(word)
                else:
                    current.words.append(word)

    def _finish(self, command: Command) -> None:
        if command.words or command.assignments:
            self.commands.append(command)

    def _skip_blanks(self) -> None:
        while self.pos < len(self.s) and self.s[self.pos] in " \t":
            self.pos += 1

    def _skip_conditional(self, depth: int) -> None:
        s = self.s
        while True:
            self._skip_blanks()
            if self.pos >= len(s):
                raise ShellSyntaxError("missing `]]`")
            end = self.pos + 2
            if s.startswith("]]", self.pos) and (end == len(s) or s[end] in _METACHARACTERS):
                self.pos = end
                return
            if s[self.pos] in _METACHARACTERS:
                self.pos += 1
            else:
                self._read_word(depth)

    def _read_target(self, depth: int = 0) -> Word:
        s = self.s
        while self.pos < len(s) and s[self.pos] in " \t":
            self.pos += 1
        if self.pos >= len(s) or s[self.pos] in _METACHARACTERS:
            raise ShellSyntaxError("a redirection has no target")
        return self._read_word(depth)

    def _read_heredoc_bodies(self) -> None:
        s = self.s
        for delimiter, strip_tabs in self._heredocs:
            while self.pos < len(s):
                end = s.find("\n", self.pos)
                line = s[self.pos : len(s) if end < 0 else end]
                self.pos = len(s) if end < 0 else end + 1
                if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                    break
        self._heredocs.clear()

    def _skip_arithmetic(self, start: int) -> None:
        depth = 2
        index = start
        while index < len(self.s):
            if self.s[index] == "(":
                depth += 1
            elif self.s[index] == ")":
                depth -= 1
                if depth == 0:
                    self.pos = index + 1
                    return
            index += 1
        raise ShellSyntaxError("missing `))`")

    # ── words ─────────────────────────────────────────────────────────────────

    def _read_word(self, depth: int) -> Word:
        s = self.s
        start = self.pos
        text: list[str] = []
        literal = True
        while self.pos < len(s):
            c = s[self.pos]
            if c in _METACHARACTERS:
                break
            if c == "'":
                end = s.find("'", self.pos + 1)
                if end < 0:
                    raise ShellSyntaxError("unterminated single quote")
                text.append(s[self.pos + 1 : end])
                self.pos = end + 1
            elif c == '"':
                literal = self._read_double_quoted(text, depth) and literal
            elif c == "\\":
                if self.pos + 1 < len(s) and s[self.pos + 1] != "\n":
                    text.append(s[self.pos + 1])
                self.pos += 2
            elif s.startswith("$'", self.pos):
                self._read_ansi_c(text)
            elif c == "$":
                literal = False
                self._read_dollar(text, depth)
            elif c == "`":
                literal = False
                self._read_backticks(text, depth)
            else:
                if c in "*?[{~":
                    literal = False
                text.append(c)
                self.pos += 1
        return Word("".join(text), s[start : self.pos], literal)

    def _read_double_quoted(self, text: list[str], depth: int) -> bool:
        s = self.s
        literal = True
        self.pos += 1
        while True:
            if self.pos >= len(s):
                raise ShellSyntaxError("unterminated double quote")
            c = s[self.pos]
            if c == '"':
                self.pos += 1
                return literal
            if c == "\\" and self.pos + 1 < len(s) and s[self.pos + 1] in '$`"\\\n':
                if s[self.pos + 1] != "\n":
                    text.append(s[self.pos + 1])
                self.pos += 2
            elif c == "$":
                literal = False
                self._read_dollar(text, depth)
            elif c == "`":
                literal = False
                self._read_backticks(text, depth)
            else:
                text.append(c)
                self.pos += 1

    def _read_ansi_c(self, text: list[str]) -> None:
        s = self.s
        index = self.pos + 2
        while index < len(s):
            if s[index] == "\\":
                if index + 1 < len(s):
                    text.append(s[index + 1])
                index += 2
            elif s[index] == "'":
                self.pos = index + 1
                return
            else:
                text.append(s[index])
                index += 1
        raise ShellSyntaxError("unterminated $'…' quote")

    def _read_dollar(self, text: list[str], depth: int) -> None:
        s = self.s
        start = self.pos
        if s.startswith("$((", self.pos):
            self._skip_arithmetic(self.pos + 3)
        elif s.startswith("$(", self.pos):
            self.pos += 2
            self.nested = True
            self.parse_list(terminator=")", nested=True, depth=depth + 1)
        elif s.startswith("${", self.pos):
            end = s.find("}", self.pos + 2)
            if end < 0:
                raise ShellSyntaxError("missing `}`")
            self.pos = end + 1
        else:
            match = _PARAMETER.match(s, self.pos)
            self.pos = match.end() if match else self.pos + 1
        text.append(s[start : self.pos])

    def _read_backticks(self, text: list[str], depth: int) -> None:
        s = self.s
        index = self.pos + 1
        inner: list[str] = []
        while index < len(s):
            c = s[index]
            if c == "\\" and index + 1 < len(s) and s[index + 1] in "`$\\":
                inner.append(s[index + 1])
                index += 2
            elif c == "`":
                break
            else:
                inner.append(c)
                index += 1
        else:
            raise ShellSyntaxError("unterminated backquote")
        if depth + 1 > _MAX_DEPTH:
            raise ShellSyntaxError("the command is nested too deeply")
        sub = _Parser("".join(inner))
        sub.parse_list(terminator=None, nested=True, depth=depth + 1)
        for command in sub.commands:
            command.nested = True
        self.commands.extend(sub.commands)
        self.nested = True
        text.append(s[self.pos : index + 1])
        self.pos = index + 1
