"""Regresiones de /products/recommended sobre SQLite en memoria.

    python3 tests/test_recommended.py     (requiere aiosqlite solo para probar)
"""
import asyncio
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@localhost/db")
os.environ.setdefault("AGENT_API_KEY", "test")

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine  # noqa: E402

from app.models import Base, GameDetail, Product, SaleDetail  # noqa: E402
from app.routers.products import _recommended_ids  # noqa: E402

PS, XBOX = 1, 2


async def _run():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        names = ('auth_user', 'products_products', 'products_consoles', 'products_products_consola',
                 'products_licenses', 'products_productaccounts', 'products_gamedetail',
                 'products_saledetail')
        await conn.run_sync(Base.metadata.create_all, tables=[Base.metadata.tables[n] for n in names])
    try:
        await _checks(engine)
    finally:
        await engine.dispose()


async def _checks(engine):
    async with AsyncSession(engine) as s:
        # id: (genero, consola, stock)
        catalog = {1: (7, PS, 5), 2: (7, PS, 5), 3: (8, PS, 5), 4: (7, XBOX, 5),
                   5: (7, PS, 0), 6: (9, XBOX, 5)}
        for pid, (genre, console, stock) in catalog.items():
            s.add(Product(id_product=pid, title=f"p{pid}", tipo_juego_id=genre, calification=0))
            s.add(GameDetail(id_game_detail=pid, producto_id=pid, consola_id=console,
                             stock=stock, precio=1000))
        s.add(SaleDetail(fecha_venta=datetime.now(), producto_id=1, usuario_id=10, combinacion_id=1))
        await s.commit()

        ids = await _recommended_ids(s, 10, 20)
        assert ids[:3] == [2, 3, 4], ids      # consola+genero, consola, genero
        assert 1 not in ids and 5 not in ids  # ya comprado, sin stock
        assert ids[3:] == [6], ids            # relleno

        anon = await _recommended_ids(s, None, 20)
        assert sorted(anon) == [1, 2, 3, 4, 6], anon
        assert await _recommended_ids(s, 99, 2) and len(await _recommended_ids(s, None, 2)) == 2


def test_recomendados():
    asyncio.run(_run())


if __name__ == "__main__":
    test_recomendados()
    print("OK")
