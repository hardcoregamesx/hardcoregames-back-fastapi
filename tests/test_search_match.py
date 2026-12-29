"""Pruebas del buscador tolerante a errores.

    python3 tests/test_search_match.py      (o con pytest)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from unidecode import unidecode

from app.services.search_match import search_ids

PRODUCTS = [
    (1, "Pokémon: Let's Go, Pikachu!"),
    (2, "Pokémon: Let's Go, Eevee!"),
    (3, "The Legend of Zelda: Breath of the Wild"),
    (4, "Super Mario Odyssey"),
    (5, "Mario Kart 8 Deluxe"),
    (6, "Pikmin 3 Deluxe"),
    (7, "Pikmin 4"),
    (8, "Grand Theft Auto V"),
    (9, "GRAND THEFT AUTO SAN ANDREAS"),
    (10, "Final Fantasy VII Remake"),
    (11, "A CUOTAS - FC 27 STANDARD"),
    (12, "Sekiro: Shadows Die Twice"),
    (13, "Super Smash Bros Ultimate"),
    (14, "Nintendo Switch Sports"),
]
ALIASES = [(13, "smash"), (5, "mario carro")]


def ids(query):
    return sorted(search_ids(query, PRODUCTS, ALIASES))


CASES = {
    # signos y tildes
    "pokemon lets go": [1, 2],
    "Pokémon: Let’s Go": [1, 2],
    # palabras en otro orden o incompletas
    "zelda breath wild": [3],
    "pikachu pokemon": [1],
    # errores de escritura
    "pokemon lest go": [1, 2],
    "picachu": [1],
    "selda": [3],
    "mario odisea": [4],
    "mariocart": [5],
    "mario kart swich": [5],
    "smash bross": [13],
    # numeros romanos y siglas
    "final fantasy 7": [10],
    "final fantasy v": [10],
    "gta 5": [],
    "gta v": [8],
    "gta san andres": [9],
    "fifa 27": [11],
    # alias completo, como antes
    "mario carro": [5],
    "switch sports": [14],
    # no inventar resultados
    "pikmin 5": [],
    "fc 26": [],
    "halo": [],
    "zzzz": [],
    "hola": [],
    "!!!": [],
    "": [],
}


def test_cases():
    wrong = {q: (ids(q), want) for q, want in CASES.items() if ids(q) != want}
    assert not wrong, f"consulta: (obtenido, esperado) {wrong}"


def test_nothing_found_before_is_lost():
    """Todo trozo de titulo que antes encontraba un producto lo sigue encontrando."""
    def old(text):
        return unidecode(text).lower().replace(" ", "")

    for pid, title in PRODUCTS:
        plain = old(title)
        for start in range(len(plain)):
            for end in range(start + 1, len(plain) + 1):
                piece = plain[start:end]
                if any(c.isalnum() for c in piece):
                    assert pid in search_ids(piece, PRODUCTS, []), (title, piece)


if __name__ == "__main__":
    test_cases()
    test_nothing_found_before_is_lost()
    print("OK")
