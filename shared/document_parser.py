"""Office and image conversion entry point for the isolated parser process."""
import sys
import zipfile
from xml.parsers import expat


WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main "


def docx(source, target):
    in_text = False

    def start(name, _attrs):
        nonlocal in_text
        if name == WORD + "t":
            in_text = True
        elif name == WORD + "tab":
            target.write("\t")
        elif name in (WORD + "br", WORD + "cr"):
            target.write("\n")

    def end(name):
        nonlocal in_text
        if name == WORD + "t":
            in_text = False
        elif name == WORD + "p":
            target.write("\n")

    def reject(*_args):
        raise ValueError("DTD is not supported")

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = lambda data: target.write(data) if in_text else None
    parser.StartDoctypeDeclHandler = reject
    with zipfile.ZipFile(source) as archive, archive.open("word/document.xml") as xml:
        total = 0
        while chunk := xml.read(65536):
            total += len(chunk)
            if total > 128 * 1024 * 1024:
                raise ValueError("Expanded document exceeds limit")
            parser.Parse(chunk, False)
        parser.Parse(b"", True)


if __name__ == "__main__":
    with open(sys.argv[2], "w", encoding="utf-8") as out:
        docx(sys.argv[1], out)
