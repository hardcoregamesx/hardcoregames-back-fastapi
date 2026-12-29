"""Busqueda de productos tolerante a como escribe la gente.

Antes solo aparecia un producto si el texto era un trozo literal del titulo
(sin espacios) o era identico a un alias: "pokemon lets go" no encontraba
"Pokemon: Let's Go". Aqui la comparacion va por niveles y solo se baja al
siguiente cuando el anterior no encontro nada:

  0. trozo del titulo o alias completo, ignorando tildes, signos y espacios
  1. todas las palabras presentes, en cualquier orden
  2. todas las palabras con errores de escritura o de como suenan

Es Python puro sobre (id, titulo, alias): el catalogo son cientos de fichas,
no hace falta nada en la base de datos.
"""
import re

from unidecode import unidecode

_MAX_CHARS = 80
_MAX_WORDS = 8
_ROMAN = {"ii": "2", "iii": "3", "iv": "4", "vi": "6", "vii": "7", "viii": "8", "ix": "9"}
# Palabras que la gente agrega y que no tienen por que estar en el titulo.
_FILLER = {"de", "del", "la", "el", "los", "las", "un", "una", "y", "en", "para",
           "the", "of", "and", "juego", "juegos", "codigo", "codigos", "digital"}
# La consola solo se ignora si ademas hay una palabra propia del juego.
_PLATFORM = {"nintendo", "switch", "ps4", "ps5", "playstation", "xbox", "pc"}
_SYNONYMS = {"fifa": "fc"}
# Si el titulo dice el nombre largo, tambien responde a la sigla.
_ACRONYMS = {"grandtheftauto": "gta", "callofduty": "cod", "reddeadredemption": "rdr"}


def words(text: str, roman: bool = True) -> list[str]:
    """'Let's Go, Pikachu!' -> ['lets', 'go', 'pikachu']."""
    plain = unidecode(text or "").lower()
    plain = re.sub(r"['`]", "", plain)
    found = re.findall(r"[a-z0-9]+", plain)
    return [_ROMAN.get(w, w) for w in found] if roman else found


def compact(text: str, roman: bool = True) -> str:
    return "".join(words(text, roman))


def _sound(word: str) -> str:
    """Clave de sonido para hispanohablantes: picachu = pikachu, selda = zelda."""
    if word.isdigit():
        return word
    s = word.replace("ph", "f").replace("ck", "k").replace("qu", "k")
    s = re.sub(r"c(?=[ei])", "s", s)
    s = s.translate(str.maketrans({"c": "k", "q": "k", "z": "s", "v": "b", "y": "i"}))
    s = s.replace("h", "") or word
    return re.sub(r"(.)\1+", r"\1", s)


def _distance(a: str, b: str, limit: int) -> int:
    """Distancia de edicion con intercambio de letras vecinas, cortada en limit+1."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    previous2: list[int] = []
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            value = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost)
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                value = min(value, previous2[j - 2] + 1)
            current.append(value)
        if min(current) > limit:
            return limit + 1
        previous2, previous = previous, current
    return previous[-1]


def _allowed_errors(word: str) -> int:
    # Numeros y codigos ("fc26", "ps5") deben coincidir exactos: 3 no es 4.
    if any(c.isdigit() for c in word) or len(word) <= 3:
        return 0
    return 1 if len(word) <= 6 else 2


def _vocabulary(texts: list[str]) -> set[str]:
    vocab: set[str] = set()
    for text in texts:
        tokens = words(text)
        vocab.update(tokens)
        # Palabras pegadas: "mariokart", "letsgo", "donkeykong".
        vocab.update(a + b for a, b in zip(tokens, tokens[1:]))
        joined = "".join(tokens)
        vocab.update(short for name, short in _ACRONYMS.items() if name in joined)
    return vocab


def _is_platform(word: str) -> bool:
    if word in _PLATFORM:
        return True
    # "swich", "nitendo": la consola mal escrita tampoco debe vaciar el resultado.
    return len(word) >= 5 and any(_distance(word, p, 1) <= 1 for p in ("switch", "nintendo", "playstation"))


def _required(query_words: list[str]) -> list[str]:
    useful = [w for w in query_words if w not in _FILLER]
    own = [w for w in useful if not _is_platform(w)]
    return own if any(len(w) >= 4 for w in own) else useful


def search_ids(query: str, products, aliases) -> list[int]:
    """Ids que responden a `query`, del mas al menos parecido.

    products: iterable de (id_product, title); aliases: de (producto_id, alias).
    """
    query = (query or "")[:_MAX_CHARS]
    q_words = words(query)[:_MAX_WORDS]
    q_compact = "".join(q_words)
    if not q_compact:
        return []

    by_product: dict[int, list[str]] = {}
    for product_id, alias in aliases:
        by_product.setdefault(product_id, []).append(alias or "")
    catalog = [(pid, title or "", by_product.get(pid, [])) for pid, title in products]

    # Nivel 0: lo que ya funcionaba, mas tildes y signos. Se mira con y sin
    # convertir romanos: "final fantasy i" es el comienzo de "Final Fantasy II".
    q_plain = compact(query, roman=False)

    def literal(title: str, alias_list: list[str]) -> bool:
        return (
            q_compact in compact(title)
            or q_plain in compact(title, roman=False)
            or any(compact(a) == q_compact for a in alias_list)
        )

    exact = [pid for pid, title, alias_list in catalog if literal(title, alias_list)]
    if exact:
        return exact

    required = _required([_SYNONYMS.get(w, w) for w in q_words])
    if not required:
        return []
    vocabs = [(pid, _vocabulary([title, *alias_list])) for pid, title, alias_list in catalog]

    # Nivel 1: todas las palabras (o su comienzo), en cualquier orden.
    def present(word: str, vocab: set[str]) -> bool:
        if word in vocab:
            return True
        return len(word) >= 3 and not word.isdigit() and any(v.startswith(word) for v in vocab)

    in_any_order = [pid for pid, vocab in vocabs if all(present(w, vocab) for w in required)]
    if in_any_order:
        return in_any_order

    # Nivel 2: errores de escritura. Se queda solo con los mas parecidos.
    cache: dict[tuple[str, str], int] = {}

    def errors(word: str, vocab: set[str]) -> int | None:
        if present(word, vocab):
            return 0
        limit = _allowed_errors(word)
        if not limit:
            return None
        sound = _sound(word)
        if len(sound) < 3:  # "zzzz" suena como "s": no dice nada
            return None
        if len(sound) < 4:  # claves de tres letras ("halo"): solo si suenan igual
            limit = 0
        best = None
        for other in vocab:
            key = (word, other)
            if key not in cache:
                other_sound = _sound(other)
                # En medios puntos: sonar igual (1) gana a una letra distinta (2).
                cache[key] = 1 if other_sound == sound else 2 * _distance(sound, other_sound, limit)
            score = cache[key]
            if score <= max(1, 2 * limit) and (best is None or score < best):
                best = score
        return best

    scored: list[tuple[int, int]] = []
    for pid, vocab in vocabs:
        total = 0
        for word in required:
            found = errors(word, vocab)
            if found is None:
                break
            total += found
        else:
            scored.append((total, pid))

    if not scored:
        return []
    best_total = min(total for total, _ in scored)
    return [pid for total, pid in sorted(scored) if total <= best_total + 1]
