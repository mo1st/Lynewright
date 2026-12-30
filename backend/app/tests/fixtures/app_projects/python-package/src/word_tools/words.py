from slugify import slugify


def make_address(text: str, longest: int = 80) -> str:
    """Turns a title into the last part of a web address."""
    return slugify(text, max_length=longest)


def count_words(text: str) -> int:
    """Counts the words of a text."""
    return len(text.split())
