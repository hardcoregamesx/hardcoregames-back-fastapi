import random
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_session
from ..models import (
    User,
    UserCustomized,
    Coupon,
    CouponRule,
    PointTransaction,
    PrizeClaim,
    Roulette,
    RoulettePrize,
    RouletteSpin,
    YoutubeMembershipLink,
)
from ..util.util_auth import get_current_user, get_current_complete_user

router = APIRouter(prefix="/rewards", tags=["rewards"])

DEFAULT_COUPON_VALIDITY_MINUTES = 60

# Premios MANUAL_CLAIM (juegos, Game Pass...): el giro entrega un cupón SIN
# descuento que solo "desbloquea" el premio al usarse en una compra. Dura un
# mes y exige una compra mínima (editable por premio en RoulettePrize.min_purchase).
PRIZE_COUPON_VALIDITY_MINUTES = 30 * 24 * 60
PRIZE_COUPON_DEFAULT_MIN_PURCHASE = 30000
SUPPORT_WHATSAPP = "573167431812"

# Ruletas especiales cuyos MANUAL_CLAIM siguen con el reclamo viejo por WhatsApp
# (sin cupón de desbloqueo). Pendiente de revisar con el dueño.
MANUAL_CLAIM_LEGACY_SLUGS = {"zelda-ocarina"}


# ============================================================================
# Helpers
# ============================================================================

async def _get_or_create_profile(session: AsyncSession, user_id: int, for_update: bool = False) -> UserCustomized:
    stmt = select(UserCustomized).where(UserCustomized.user_id == user_id)
    if for_update:
        # UserCustomized.user es lazy="joined": sin `of=`, Postgres rechaza el
        # FOR UPDATE porque arrastra el LEFT OUTER JOIN hacia auth_user
        # ("cannot be applied to the nullable side of an outer join").
        # Bloqueando explicitamente solo esta tabla se evita el problema.
        stmt = stmt.with_for_update(of=UserCustomized)
    result = await session.execute(stmt)
    profile = result.scalars().first()
    if profile is None:
        profile = UserCustomized(user_id=user_id, puntos=0, balance_exchange=0)
        session.add(profile)
        await session.flush()
    return profile


async def _record_points(
    session: AsyncSession,
    user_id: int,
    delta: int,
    balance_after: int,
    reason: str,
    reference_type: str | None = None,
    reference_id: str | None = None,
    description: str = "",
) -> None:
    session.add(
        PointTransaction(
            user_id=user_id,
            delta=delta,
            balance_after=balance_after,
            reason=reason,
            reference_type=reference_type,
            reference_id=reference_id,
            description=description,
        )
    )


def _prize_min_purchase(prize: RoulettePrize) -> int:
    return prize.min_purchase or PRIZE_COUPON_DEFAULT_MIN_PURCHASE


async def _exclude_open_claim_prizes(
    session: AsyncSession, user_id: int, prizes: list[RoulettePrize]
) -> list[RoulettePrize]:
    """Un solo cupón de premio abierto por premio: si el usuario ya tiene el
    cupón de "Juego PlayStation" sin usar y vigente, ese premio sale del sorteo
    hasta que lo use o venza (evita acumular varios y gastarlos en una compra)."""
    manual_ids = [p.id for p in prizes if p.prize_type == "MANUAL_CLAIM"]
    if not manual_ids:
        return prizes
    result = await session.execute(
        select(PrizeClaim.prize_id)
        .join(Coupon, Coupon.id_coupon == PrizeClaim.coupon_id)
        .where(
            PrizeClaim.user_id == user_id,
            PrizeClaim.status == "LOCKED",
            PrizeClaim.prize_id.in_(manual_ids),
            Coupon.expiration_date > datetime.now(timezone.utc),
        )
    )
    blocked = set(result.scalars().all())
    return [p for p in prizes if p.id not in blocked]


async def _build_prize_coupon(session: AsyncSession, user_id: int, prize: RoulettePrize) -> Coupon:
    """Cupón de un premio MANUAL_CLAIM: sin descuento, de un solo uso y con
    compra mínima. Las reglas son las mismas `products_couponrule` que ya
    validan el checkout de Django y de FastAPI, así que no hay lógica nueva
    de validación."""
    validity = prize.coupon_validity_minutes or PRIZE_COUPON_VALIDITY_MINUTES
    coupon = Coupon(
        name_coupon=f"PREM-{user_id}-{int(datetime.now(timezone.utc).timestamp())}",
        expiration_date=datetime.now(timezone.utc) + timedelta(minutes=validity),
        is_valid=True,
        user_id=user_id,
        discount_type="PERCENTAGE",
        fixed_amount=0,
        percentage_off=0,
        source="ROULETTE",
    )
    session.add(coupon)
    await session.flush()
    session.add_all([
        CouponRule(
            coupon_id=coupon.id_coupon,
            rule_type="min_order_amount",
            operator="gte",
            value={"amount": _prize_min_purchase(prize), "include_restricted_items": True},
        ),
        CouponRule(
            coupon_id=coupon.id_coupon,
            rule_type="usage_limit_per_user",
            operator="lte",
            value={"limit": 1},
        ),
        CouponRule(
            coupon_id=coupon.id_coupon,
            rule_type="usage_limit_total",
            operator="lte",
            value={"limit": 1},
        ),
    ])
    return coupon


def _add_discount_rules(session: AsyncSession, coupon: Coupon, prize: RoulettePrize) -> None:
    """Reglas de un cupón de descuento: un solo uso y, si el premio la tiene,
    compra mínima (RoulettePrize.min_purchase). Sin estas reglas el checkout
    no exige ninguna de las dos."""
    rules = [
        ("usage_limit_per_user", "lte", {"limit": 1}),
        ("usage_limit_total", "lte", {"limit": 1}),
    ]
    if prize.min_purchase:
        rules.append(("min_order_amount", "gte", {"amount": prize.min_purchase}))
    for rule_type, operator, value in rules:
        session.add(
            CouponRule(coupon_id=coupon.id_coupon, rule_type=rule_type, operator=operator, value=value)
        )


def _pick_weighted_prize(prizes: list[RoulettePrize]) -> RoulettePrize:
    eligible = [p for p in prizes if p.stock is None or p.stock > 0]
    if not eligible:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No hay premios disponibles en este momento.",
        )
    total_weight = sum(p.weight for p in eligible)
    if total_weight <= 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="La ruleta no está configurada correctamente.",
        )
    roll = random.SystemRandom().uniform(0, total_weight)
    cumulative = 0
    for prize in eligible:
        cumulative += prize.weight
        if roll <= cumulative:
            return prize
    return eligible[-1]


def _serialize_prize_public(p: RoulettePrize) -> dict:
    return {
        "id": p.id,
        "name": p.name,
        "color": p.color,
        "display_order": p.display_order,
    }


DEFAULT_ROULETTE_SLUG = "default"


def _serialize_spin_result(spin: RouletteSpin, prize: RoulettePrize, coupon: Coupon | None, points_after: int) -> dict:
    is_prize_coupon = prize.prize_type == "MANUAL_CLAIM" and coupon is not None
    if is_prize_coupon:
        min_purchase = f"{_prize_min_purchase(prize):,}".replace(",", ".")
        claim_message = (
            f"¡Ganaste {prize.name}! Aplica el cupón {coupon.name_coupon} en una compra "
            f"de mínimo ${min_purchase} (no da descuento, desbloquea tu premio) antes del "
            f"{coupon.expiration_date.strftime('%d/%m/%Y')}. Cuando tu compra se apruebe, "
            "reclama tu premio desde Mis cupones o la pantalla de tu pedido."
        )
    elif prize.prize_type == "MANUAL_CLAIM":
        # Giros anteriores a los premios con cupón: se reclaman por WhatsApp.
        claim_message = f"Escríbenos por WhatsApp con tu código de giro #{spin.id} para reclamar tu premio."
    elif coupon is not None and prize.min_purchase:
        minimum = f"{prize.min_purchase:,}".replace(",", ".")
        claim_message = f"Válido en compras desde ${minimum}."
    else:
        claim_message = None
    return {
        "spin_id": spin.id,
        "prize": {
            "id": prize.id,
            "name": prize.name,
            "prize_type": prize.prize_type,
            "color": prize.color,
        },
        "coupon": (
            {
                "code": coupon.name_coupon,
                "discount_type": coupon.discount_type,
                "fixed_amount": coupon.fixed_amount,
                "percentage_off": coupon.percentage_off,
                "expiration_date": coupon.expiration_date.isoformat(),
                "unlocks_prize": is_prize_coupon,
                "min_purchase": _prize_min_purchase(prize) if is_prize_coupon else prize.min_purchase,
            }
            if coupon
            else None
        ),
        "claim_message": claim_message,
        "points_after": points_after,
    }


# ============================================================================
# GET /rewards/roulettes — lists every active, non-VIP roulette (for the
# roulette picker: with only one, the frontend skips straight to it)
# ============================================================================

@router.get("/roulettes")
async def list_roulettes(
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    result = await session.execute(
        select(Roulette)
        .where(Roulette.is_active.is_(True), Roulette.requires_membership.is_(False))
        .order_by(Roulette.id.asc())
    )
    roulettes = result.scalars().all()
    return {
        "data": [{"roulette_id": r.id, "slug": r.slug, "name": r.name} for r in roulettes]
    }


# ============================================================================
# GET /rewards/roulette — public config for rendering the wheel
# ============================================================================

@router.get("/roulette")
async def get_roulette_config(
    slug: str = Query(DEFAULT_ROULETTE_SLUG),
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    result = await session.execute(
        select(Roulette)
        .where(Roulette.is_active.is_(True), Roulette.requires_membership.is_(False), Roulette.slug == slug)
        .order_by(Roulette.id.desc())
    )
    roulette = result.scalars().first()
    if not roulette:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No hay una ruleta activa.")

    prizes_result = await session.execute(
        select(RoulettePrize)
        .where(RoulettePrize.roulette_id == roulette.id, RoulettePrize.is_active.is_(True))
        .order_by(RoulettePrize.display_order.asc())
    )
    prizes = prizes_result.scalars().all()

    profile = await _get_or_create_profile(session, current_user.id)
    await session.commit()

    spins_today = 0
    if roulette.max_spins_per_day:
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        count_result = await session.execute(
            select(func.count(RouletteSpin.id)).where(
                RouletteSpin.user_id == current_user.id,
                RouletteSpin.roulette_id == roulette.id,
                RouletteSpin.created_at >= today_start,
            )
        )
        spins_today = count_result.scalar() or 0

    return {
        "roulette_id": roulette.id,
        "slug": roulette.slug,
        "name": roulette.name,
        "notice": roulette.notice,
        "cost_points": roulette.cost_points,
        "max_spins_per_day": roulette.max_spins_per_day,
        "spins_today": spins_today,
        "user_points": int(profile.puntos or 0),
        # El giro exige registro completo (get_current_complete_user); se
        # expone aqui para que la ruleta avise ANTES de girar en vez de
        # mostrar el 403 recien al intentarlo.
        "is_guest_account": bool(profile.is_guest_account),
        "prizes": [_serialize_prize_public(p) for p in prizes],
    }


# ============================================================================
# POST /rewards/roulette/spin — the only place a prize is decided
# ============================================================================

class SpinRequest(BaseModel):
    idempotency_key: str = Field(..., min_length=8, max_length=100)
    # Debe ser la misma ruleta que devolvió GET /rewards/roulette para esta
    # pantalla -- sin esto, con 2+ ruletas no-VIP activas el giro podría
    # cobrar/premiar contra una ruleta distinta a la que el usuario está
    # viendo. None (clientes viejos) = ruleta "default", igual que el GET.
    slug: str | None = None


@router.post("/roulette/spin")
async def spin_roulette(
    payload: SpinRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_complete_user),
):
    # Safe retry: if this idempotency_key was already processed, return the
    # same result instead of charging the user again.
    existing = await session.execute(
        select(RouletteSpin).where(RouletteSpin.idempotency_key == payload.idempotency_key)
    )
    existing_spin = existing.scalars().first()
    if existing_spin:
        if existing_spin.user_id != current_user.id:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Clave de idempotencia inválida.")
        prize_result = await session.execute(
            select(RoulettePrize).where(RoulettePrize.id == existing_spin.prize_id)
        )
        prize = prize_result.scalars().first()
        coupon = None
        if existing_spin.coupon_id:
            coupon_result = await session.execute(select(Coupon).where(Coupon.id_coupon == existing_spin.coupon_id))
            coupon = coupon_result.scalars().first()
        profile = await _get_or_create_profile(session, current_user.id)
        return _serialize_spin_result(existing_spin, prize, coupon, int(profile.puntos or 0))

    roulette_result = await session.execute(
        select(Roulette)
        .where(
            Roulette.is_active.is_(True),
            Roulette.requires_membership.is_(False),
            Roulette.slug == (payload.slug or DEFAULT_ROULETTE_SLUG),
        )
        .order_by(Roulette.id.desc())
    )
    roulette = roulette_result.scalars().first()
    if not roulette:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No hay una ruleta activa.")

    if roulette.max_spins_per_day:
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        count_result = await session.execute(
            select(func.count(RouletteSpin.id)).where(
                RouletteSpin.user_id == current_user.id,
                RouletteSpin.roulette_id == roulette.id,
                RouletteSpin.created_at >= today_start,
            )
        )
        if (count_result.scalar() or 0) >= roulette.max_spins_per_day:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Alcanzaste el máximo de giros de hoy.",
            )

    # Row lock: two concurrent spins for the same user must not both read the
    # same balance and both succeed.
    profile = await _get_or_create_profile(session, current_user.id, for_update=True)

    if int(profile.puntos or 0) < roulette.cost_points:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No tienes suficientes puntos para girar la ruleta.",
        )

    prizes_result = await session.execute(
        select(RoulettePrize).where(RoulettePrize.roulette_id == roulette.id, RoulettePrize.is_active.is_(True))
    )
    prizes = list(prizes_result.scalars().all())

    # Enforce max_per_user: exclude prizes this user already exhausted.
    limited_prize_ids = [p.id for p in prizes if p.max_per_user is not None]
    user_prize_counts: dict[int, int] = {}
    if limited_prize_ids:
        counts_result = await session.execute(
            select(RouletteSpin.prize_id, func.count(RouletteSpin.id))
            .where(RouletteSpin.user_id == current_user.id, RouletteSpin.prize_id.in_(limited_prize_ids))
            .group_by(RouletteSpin.prize_id)
        )
        user_prize_counts = dict(counts_result.all())

    eligible_prizes = [
        p for p in prizes
        if p.max_per_user is None or user_prize_counts.get(p.id, 0) < p.max_per_user
    ]
    eligible_prizes = await _exclude_open_claim_prizes(session, current_user.id, eligible_prizes)
    prize = _pick_weighted_prize(eligible_prizes)

    points_before = int(profile.puntos or 0)
    points_after = points_before - roulette.cost_points
    profile.puntos = points_after

    await _record_points(
        session,
        user_id=current_user.id,
        delta=-roulette.cost_points,
        balance_after=points_after,
        reason="ROULETTE_SPIN",
        reference_type="roulette",
        reference_id=str(roulette.id),
        description=f"Giro de ruleta: {roulette.name}",
    )

    coupon: Coupon | None = None
    if prize.prize_type in ("COUPON_FIXED", "COUPON_PERCENT"):
        validity_minutes = prize.coupon_validity_minutes or DEFAULT_COUPON_VALIDITY_MINUTES
        expiration = datetime.now(timezone.utc) + timedelta(minutes=validity_minutes)
        coupon = Coupon(
            name_coupon=f"RUL-{current_user.id}-{int(datetime.now(timezone.utc).timestamp())}",
            expiration_date=expiration,
            is_valid=True,
            user_id=current_user.id,
            discount_type="FIXED_AMOUNT" if prize.prize_type == "COUPON_FIXED" else "PERCENTAGE",
            fixed_amount=prize.value if prize.prize_type == "COUPON_FIXED" else 0,
            percentage_off=prize.value if prize.prize_type == "COUPON_PERCENT" else 0,
            source="ROULETTE",
        )
        session.add(coupon)
        await session.flush()
        _add_discount_rules(session, coupon, prize)
    elif prize.prize_type == "MANUAL_CLAIM" and roulette.slug not in MANUAL_CLAIM_LEGACY_SLUGS:
        coupon = await _build_prize_coupon(session, current_user.id, prize)
    elif prize.prize_type == "POINTS":
        points_after += prize.value
        profile.puntos = points_after
        await _record_points(
            session,
            user_id=current_user.id,
            delta=prize.value,
            balance_after=points_after,
            reason="ROULETTE_SPIN",
            reference_type="roulette_prize",
            reference_id=str(prize.id),
            description=f"Premio de ruleta: {prize.name}",
        )

    if prize.stock is not None:
        prize.stock = prize.stock - 1

    spin = RouletteSpin(
        user_id=current_user.id,
        roulette_id=roulette.id,
        prize_id=prize.id,
        points_spent=roulette.cost_points,
        coupon_id=coupon.id_coupon if coupon else None,
        idempotency_key=payload.idempotency_key,
    )
    session.add(spin)
    if prize.prize_type == "MANUAL_CLAIM" and coupon is not None:
        await session.flush()
        session.add(
            PrizeClaim(
                user_id=current_user.id,
                spin_id=spin.id,
                prize_id=prize.id,
                prize_name=prize.name,
                coupon_id=coupon.id_coupon,
                status="LOCKED",
            )
        )

    try:
        await session.commit()
    except IntegrityError:
        # Concurrent request beat us to the same idempotency_key.
        await session.rollback()
        existing = await session.execute(
            select(RouletteSpin).where(RouletteSpin.idempotency_key == payload.idempotency_key)
        )
        existing_spin = existing.scalars().first()
        if not existing_spin:
            raise
        prize_result = await session.execute(select(RoulettePrize).where(RoulettePrize.id == existing_spin.prize_id))
        prize = prize_result.scalars().first()
        coupon = None
        if existing_spin.coupon_id:
            coupon_result = await session.execute(select(Coupon).where(Coupon.id_coupon == existing_spin.coupon_id))
            coupon = coupon_result.scalars().first()
        profile = await _get_or_create_profile(session, current_user.id)
        return _serialize_spin_result(existing_spin, prize, coupon, int(profile.puntos or 0))

    await session.refresh(spin)
    return _serialize_spin_result(spin, prize, coupon, points_after)


# ============================================================================
# Ruleta VIP (solo miembros de YouTube con membresia activa)
# ----------------------------------------------------------------------------
# Reusa rewards_roulette/rewards_rouletteprize/rewards_roulettespin en vez de
# tablas paralelas: se distingue por Roulette.requires_membership = true (el
# admin de Django crea esa segunda fila, con su propio set de premios) y usa
# max_spins_per_month en vez de max_spins_per_day. La seleccion de premio y
# el pago (_pick_weighted_prize, cupon/puntos, stock, idempotencia) son
# exactamente el mismo codigo que la ruleta normal -- se duplica aqui en vez
# de refactorizar spin_roulette porque ese endpoint ya esta en produccion
# real con dinero/puntos de por medio, y el riesgo de una regresion ahi pesa
# mas que el codigo repetido.
# ============================================================================

async def _get_active_membership_tier(session: AsyncSession, user_id: int) -> str | None:
    result = await session.execute(
        select(YoutubeMembershipLink).where(
            YoutubeMembershipLink.user_id == user_id, YoutubeMembershipLink.status == "ACTIVE"
        )
    )
    link = result.scalars().first()
    return link.tier if link else None


def _current_month_start() -> datetime:
    now = datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


@router.get("/vip-roulette")
async def get_vip_roulette_config(
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    tier = await _get_active_membership_tier(session, current_user.id)
    if tier is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Necesitas una membresía de YouTube activa para ver la ruleta VIP.",
        )

    result = await session.execute(
        select(Roulette).where(Roulette.is_active.is_(True), Roulette.requires_membership.is_(True)).order_by(Roulette.id.desc())
    )
    roulette = result.scalars().first()
    if not roulette:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="La ruleta VIP todavía no está configurada.")

    prizes_result = await session.execute(
        select(RoulettePrize)
        .where(RoulettePrize.roulette_id == roulette.id, RoulettePrize.is_active.is_(True))
        .order_by(RoulettePrize.display_order.asc())
    )
    prizes = prizes_result.scalars().all()

    profile = await _get_or_create_profile(session, current_user.id)
    await session.commit()

    spins_this_month = 0
    if roulette.max_spins_per_month:
        month_start = _current_month_start()
        count_result = await session.execute(
            select(func.count(RouletteSpin.id)).where(
                RouletteSpin.user_id == current_user.id,
                RouletteSpin.roulette_id == roulette.id,
                RouletteSpin.created_at >= month_start,
            )
        )
        spins_this_month = count_result.scalar() or 0

    return {
        "roulette_id": roulette.id,
        "name": roulette.name,
        "cost_points": roulette.cost_points,
        "max_spins_per_month": roulette.max_spins_per_month,
        "spins_this_month": spins_this_month,
        "user_points": int(profile.puntos or 0),
        # El giro exige registro completo (get_current_complete_user); se
        # expone aqui para que la ruleta avise ANTES de girar en vez de
        # mostrar el 403 recien al intentarlo.
        "is_guest_account": bool(profile.is_guest_account),
        "prizes": [_serialize_prize_public(p) for p in prizes],
    }


@router.post("/vip-roulette/spin")
async def spin_vip_roulette(
    payload: SpinRequest,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_complete_user),
):
    tier = await _get_active_membership_tier(session, current_user.id)
    if tier is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Necesitas una membresía de YouTube activa para girar la ruleta VIP.",
        )

    existing = await session.execute(
        select(RouletteSpin).where(RouletteSpin.idempotency_key == payload.idempotency_key)
    )
    existing_spin = existing.scalars().first()
    if existing_spin:
        if existing_spin.user_id != current_user.id:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Clave de idempotencia inválida.")
        prize_result = await session.execute(
            select(RoulettePrize).where(RoulettePrize.id == existing_spin.prize_id)
        )
        prize = prize_result.scalars().first()
        coupon = None
        if existing_spin.coupon_id:
            coupon_result = await session.execute(select(Coupon).where(Coupon.id_coupon == existing_spin.coupon_id))
            coupon = coupon_result.scalars().first()
        profile = await _get_or_create_profile(session, current_user.id)
        return _serialize_spin_result(existing_spin, prize, coupon, int(profile.puntos or 0))

    roulette_result = await session.execute(
        select(Roulette).where(Roulette.is_active.is_(True), Roulette.requires_membership.is_(True)).order_by(Roulette.id.desc())
    )
    roulette = roulette_result.scalars().first()
    if not roulette:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="La ruleta VIP todavía no está configurada.")

    if roulette.max_spins_per_month:
        month_start = _current_month_start()
        count_result = await session.execute(
            select(func.count(RouletteSpin.id)).where(
                RouletteSpin.user_id == current_user.id,
                RouletteSpin.roulette_id == roulette.id,
                RouletteSpin.created_at >= month_start,
            )
        )
        if (count_result.scalar() or 0) >= roulette.max_spins_per_month:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Ya usaste tu giro VIP de este mes.",
            )

    profile = await _get_or_create_profile(session, current_user.id, for_update=True)

    if int(profile.puntos or 0) < roulette.cost_points:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No tienes suficientes puntos para girar la ruleta VIP.",
        )

    prizes_result = await session.execute(
        select(RoulettePrize).where(RoulettePrize.roulette_id == roulette.id, RoulettePrize.is_active.is_(True))
    )
    prizes = list(prizes_result.scalars().all())

    limited_prize_ids = [p.id for p in prizes if p.max_per_user is not None]
    user_prize_counts: dict[int, int] = {}
    if limited_prize_ids:
        counts_result = await session.execute(
            select(RouletteSpin.prize_id, func.count(RouletteSpin.id))
            .where(RouletteSpin.user_id == current_user.id, RouletteSpin.prize_id.in_(limited_prize_ids))
            .group_by(RouletteSpin.prize_id)
        )
        user_prize_counts = dict(counts_result.all())

    eligible_prizes = [
        p for p in prizes
        if p.max_per_user is None or user_prize_counts.get(p.id, 0) < p.max_per_user
    ]
    eligible_prizes = await _exclude_open_claim_prizes(session, current_user.id, eligible_prizes)
    prize = _pick_weighted_prize(eligible_prizes)

    points_before = int(profile.puntos or 0)
    points_after = points_before - roulette.cost_points
    profile.puntos = points_after

    await _record_points(
        session,
        user_id=current_user.id,
        delta=-roulette.cost_points,
        balance_after=points_after,
        reason="ROULETTE_SPIN",
        reference_type="vip_roulette",
        reference_id=str(roulette.id),
        description=f"Giro de ruleta VIP: {roulette.name}",
    )

    coupon: Coupon | None = None
    if prize.prize_type in ("COUPON_FIXED", "COUPON_PERCENT"):
        validity_minutes = prize.coupon_validity_minutes or DEFAULT_COUPON_VALIDITY_MINUTES
        expiration = datetime.now(timezone.utc) + timedelta(minutes=validity_minutes)
        coupon = Coupon(
            name_coupon=f"VIP-{current_user.id}-{int(datetime.now(timezone.utc).timestamp())}",
            expiration_date=expiration,
            is_valid=True,
            user_id=current_user.id,
            discount_type="FIXED_AMOUNT" if prize.prize_type == "COUPON_FIXED" else "PERCENTAGE",
            fixed_amount=prize.value if prize.prize_type == "COUPON_FIXED" else 0,
            percentage_off=prize.value if prize.prize_type == "COUPON_PERCENT" else 0,
            source="ROULETTE",
        )
        session.add(coupon)
        await session.flush()
        _add_discount_rules(session, coupon, prize)
    elif prize.prize_type == "MANUAL_CLAIM" and roulette.slug not in MANUAL_CLAIM_LEGACY_SLUGS:
        coupon = await _build_prize_coupon(session, current_user.id, prize)
    elif prize.prize_type == "POINTS":
        points_after += prize.value
        profile.puntos = points_after
        await _record_points(
            session,
            user_id=current_user.id,
            delta=prize.value,
            balance_after=points_after,
            reason="ROULETTE_SPIN",
            reference_type="vip_roulette_prize",
            reference_id=str(prize.id),
            description=f"Premio de ruleta VIP: {prize.name}",
        )

    if prize.stock is not None:
        prize.stock = prize.stock - 1

    spin = RouletteSpin(
        user_id=current_user.id,
        roulette_id=roulette.id,
        prize_id=prize.id,
        points_spent=roulette.cost_points,
        coupon_id=coupon.id_coupon if coupon else None,
        idempotency_key=payload.idempotency_key,
    )
    session.add(spin)
    if prize.prize_type == "MANUAL_CLAIM" and coupon is not None:
        await session.flush()
        session.add(
            PrizeClaim(
                user_id=current_user.id,
                spin_id=spin.id,
                prize_id=prize.id,
                prize_name=prize.name,
                coupon_id=coupon.id_coupon,
                status="LOCKED",
            )
        )

    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        existing = await session.execute(
            select(RouletteSpin).where(RouletteSpin.idempotency_key == payload.idempotency_key)
        )
        existing_spin = existing.scalars().first()
        if not existing_spin:
            raise
        prize_result = await session.execute(select(RoulettePrize).where(RoulettePrize.id == existing_spin.prize_id))
        prize = prize_result.scalars().first()
        coupon = None
        if existing_spin.coupon_id:
            coupon_result = await session.execute(select(Coupon).where(Coupon.id_coupon == existing_spin.coupon_id))
            coupon = coupon_result.scalars().first()
        profile = await _get_or_create_profile(session, current_user.id)
        return _serialize_spin_result(existing_spin, prize, coupon, int(profile.puntos or 0))

    await session.refresh(spin)
    return _serialize_spin_result(spin, prize, coupon, points_after)


# ============================================================================
# GET /rewards/points/history
# ============================================================================

@router.get("/points/history")
async def get_points_history(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    result = await session.execute(
        select(PointTransaction)
        .where(PointTransaction.user_id == current_user.id)
        .order_by(PointTransaction.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = result.scalars().all()
    return {
        "data": [
            {
                "id": t.id,
                "delta": t.delta,
                "balance_after": t.balance_after,
                "reason": t.reason,
                "description": t.description,
                "created_at": t.created_at.isoformat(),
            }
            for t in rows
        ]
    }


# ============================================================================
# GET /rewards/coupons/mine
# ============================================================================

@router.get("/coupons/mine")
async def get_my_coupons(
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    now = datetime.now(timezone.utc)
    result = await session.execute(
        select(Coupon, PrizeClaim.prize_name)
        .outerjoin(PrizeClaim, PrizeClaim.coupon_id == Coupon.id_coupon)
        .where(
            Coupon.user_id == current_user.id,
            Coupon.is_valid.is_(True),
            Coupon.expiration_date > now,
            # Un cupón de premio ya usado deja de ser "activo": su estado vive
            # en /rewards/prizes/mine.
            or_(PrizeClaim.id.is_(None), PrizeClaim.status == "LOCKED"),
        )
        .order_by(Coupon.expiration_date.asc())
    )
    rows = result.all()
    min_purchases = await _prize_coupon_min_purchases(session, [c.id_coupon for c, _ in rows])
    return {
        "data": [
            {
                "code": c.name_coupon,
                "discount_type": c.discount_type,
                "fixed_amount": c.fixed_amount,
                "percentage_off": c.percentage_off,
                "source": c.source,
                "expiration_date": c.expiration_date.isoformat(),
                "unlocks_prize": prize_name,
                "min_purchase": min_purchases.get(c.id_coupon),
            }
            for c, prize_name in rows
        ]
    }


async def _prize_coupon_min_purchases(session: AsyncSession, coupon_ids: list[int]) -> dict[int, int]:
    if not coupon_ids:
        return {}
    result = await session.execute(
        select(CouponRule.coupon_id, CouponRule.value).where(
            CouponRule.coupon_id.in_(coupon_ids), CouponRule.rule_type == "min_order_amount"
        )
    )
    return {
        coupon_id: int(value.get("amount", 0))
        for coupon_id, value in result.all()
        if isinstance(value, dict)
    }


# ============================================================================
# Premios por reclamar (MANUAL_CLAIM -> cupón -> compra -> reclamo)
# ============================================================================

def _claim_whatsapp_url(claim: PrizeClaim) -> str:
    text = (
        f"Hola, quiero reclamar mi premio de la ruleta: {claim.prize_name}. "
        f"Giro #{claim.spin_id}, premio #{claim.id}"
        + (f", compra (productos {claim.order_id})" if claim.order_id else "")
        + "."
    )
    return f"https://wa.me/{SUPPORT_WHATSAPP}?text={quote(text)}"


def _serialize_claim(claim: PrizeClaim, coupon: Coupon | None, min_purchase: int | None) -> dict:
    now = datetime.now(timezone.utc)
    status_value = claim.status
    # LOCKED con cupón vencido (o ya purgado por purge_expired_coupons) = perdido.
    expired = claim.status == "LOCKED" and (coupon is None or coupon.expiration_date <= now)
    return {
        "id": claim.id,
        "prize_name": claim.prize_name,
        "status": "EXPIRED" if expired else status_value,
        "coupon_code": coupon.name_coupon if coupon else None,
        "coupon_expiration": coupon.expiration_date.isoformat() if coupon else None,
        "min_purchase": min_purchase,
        "order_id": claim.order_id,
        "unlocked_at": claim.unlocked_at.isoformat() if claim.unlocked_at else None,
        "requested_at": claim.requested_at.isoformat() if claim.requested_at else None,
        "delivered_at": claim.delivered_at.isoformat() if claim.delivered_at else None,
        "whatsapp_url": _claim_whatsapp_url(claim) if claim.status in ("UNLOCKED", "REQUESTED") else None,
    }


@router.get("/prizes/mine")
async def get_my_prizes(
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    result = await session.execute(
        select(PrizeClaim, Coupon)
        .outerjoin(Coupon, Coupon.id_coupon == PrizeClaim.coupon_id)
        .where(PrizeClaim.user_id == current_user.id, PrizeClaim.status != "CANCELLED")
        .order_by(PrizeClaim.created_at.desc())
    )
    rows = result.all()
    min_purchases = await _prize_coupon_min_purchases(session, [c.id_coupon for _, c in rows if c])
    return {
        "data": [
            _serialize_claim(claim, coupon, min_purchases.get(coupon.id_coupon) if coupon else None)
            for claim, coupon in rows
        ]
    }


@router.post("/prizes/{claim_id}/claim")
async def claim_prize(
    claim_id: int,
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """El cliente pulsa "Reclamar": solo con el premio ya desbloqueado (pedido
    con el cupón aprobado). Marca REQUESTED y devuelve el enlace de WhatsApp;
    la entrega la hace soporte y la marca DELIVERED desde el admin. Idempotente."""
    result = await session.execute(
        select(PrizeClaim).where(PrizeClaim.id == claim_id, PrizeClaim.user_id == current_user.id).with_for_update()
    )
    claim = result.scalars().first()
    if not claim or claim.status == "CANCELLED":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Premio no encontrado.")
    if claim.status == "LOCKED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Todavía no puedes reclamarlo: usa tu cupón en una compra y espera a que se apruebe.",
        )
    if claim.status == "UNLOCKED":
        claim.status = "REQUESTED"
        claim.requested_at = datetime.now(timezone.utc)
        await session.commit()
        await session.refresh(claim)
    coupon = None
    if claim.coupon_id:
        coupon = (await session.execute(select(Coupon).where(Coupon.id_coupon == claim.coupon_id))).scalars().first()
    return _serialize_claim(claim, coupon, None)
