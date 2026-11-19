"""Conservative rejection proofs for Go assembly files and file-local TEXTs."""

from pathlib import PurePosixPath
import re


# Portable filename suffixes common to the supported Go toolchains. Unrecognized
# suffixes and compiler-supplied tags cannot establish a negative proof.
OS_TAGS = set("aix android darwin dragonfly freebsd illumos ios js linux netbsd openbsd plan9 solaris windows".split())
ARCH_TAGS = set("386 amd64 arm arm64 mips mipsle mips64 mips64le ppc64 ppc64le riscv64 s390x wasm".split())
OS_ALIAS = {"android": "linux", "ios": "darwin", "illumos": "solaris"}
# Only use filename conventions already recognized by early module-aware Go.
SUFFIX_OS = set("android darwin dragonfly freebsd linux netbsd openbsd plan9 solaris windows".split())


def build_proof(source, function, context):
    goos = context["goos"]
    enabled = {function["goarch"], goos, OS_ALIAS.get(goos), *context["tags"]}

    def false_literal(literal):
        name = literal.lstrip("!")
        if not re.fullmatch(r"!?[\w.]+", literal):
            return False
        if literal.startswith("!"):
            return name in enabled
        # Missing tool tags, release tags and build-mode tags can be implicit.
        return name in OS_TAGS | ARCH_TAGS and name not in enabled

    name = PurePosixPath(function["file"]).name.split(".", 1)[0]
    suffixes = name.split("_")[1:]
    if suffixes and suffixes[-1] == "test":
        suffixes.pop()
    if suffixes and suffixes[-1] in ARCH_TAGS:
        if suffixes.pop() != function["goarch"]:
            return set()  # A misclassified source arch is not proof of dead code.
    if suffixes and suffixes[-1] in SUFFIX_OS and false_literal(suffixes[-1]):
        return {1}

    # Inspect only the leading line-comment header with a terminating blank
    # line. Accept flat conjunctions/disjunctions; unknown forms stay in scope.
    header = []
    end = 0
    for line in source.splitlines():
        text = line.strip()
        if text and not text.startswith("//"):
            break
        header.append(text)
        if not text:
            end = len(header)
    modern, legacy = [], set()
    for i, line in enumerate(header[:end], 1):
        if match := re.fullmatch(r"//go:build\s+([\w.!&| \t]+)", line):
            clauses = [part.strip().split("&&") for part in match[1].split("||")]
            modern.append((i, all(any(false_literal(atom.strip()) for atom in clause) for clause in clauses)))
        elif line.startswith("//go:build"):
            return set()
        if match := re.fullmatch(r"//\s*\+build\s+([\w.,! \t]+)", line):
            if all(any(false_literal(lit) for lit in term.split(",")) for term in match[1].split()):
                legacy.add(i)
    if source.count("//go:build") != len(modern):
        # A later directive may override the legacy header. Leave unfamiliar
        # placement or block-comment preambles to the actual Go toolchain.
        return set()
    if modern:
        if len(modern) != 1 or not modern[0][1] or not legacy:
            return set()  # A modern-only line may be ignored by older compatible toolchains.
        return {modern[0][0], *legacy}
    return legacy


def private_text_proof(source, function):
    match = re.fullmatch(r"·?([A-Za-z_][A-Za-z_0-9]*)<>\(SB\)", function["symbol"])
    if not match or re.search(r"^\s*#|\\\r?\n|/\*|\x00", source, re.M):
        return set()
    # Go file-local symbols cannot be named by other files. Every explicit
    # occurrence except the declaration (including address-taking) keeps it live.
    symbol = match[1]
    declaration = re.compile(r"^\s*TEXT\s+·?" + re.escape(symbol) + r"\s*<\s*>\s*\(\s*SB\s*\)\s*,")
    locations = set()
    for i, line in enumerate(source.splitlines(), 1):
        if found := declaration.match(line):
            locations.add(i)
            line = line[found.end():]
        if re.search(r"(?<!\w)" + re.escape(symbol) + r"(?!\w)", line):
            return set()
    return locations if len(locations) == 1 else set()
