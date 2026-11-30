import uuid
from datetime import datetime, timezone
from enum import Enum as PyEnum

from sqlalchemy import (
    Column, String, DateTime, Boolean, Integer, Numeric, Text, Enum,
    ForeignKey, JSON, UniqueConstraint, CheckConstraint, Index, text, func,
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship

from app.db.base import Base


def utcnow():
    return datetime.now(timezone.utc)


class DocumentStatus(str, PyEnum):
    draft = "draft"
    processing = "processing"
    accepted = "accepted"


class DocumentKind(str, PyEnum):
    """
    Тип МС-документа, к которому привязан наш Document.
    supply        — Поступление (приёмка): коды пишутся в МС (trackingCodes).
    demand        — Отгрузка покупателю.
    loss          — Списание.
    move          — Перемещение.
    salesreturn   — Возврат покупателя.
    Проверка КМ по умолчанию без API ЧЗ; API ЧЗ + УКЭП — только для SSCC-коробов
    при включённом режиме в настройках.
    """
    supply = "supply"
    demand = "demand"
    loss = "loss"
    move = "move"
    salesreturn = "salesreturn"


class ScanStatus(str, PyEnum):
    pending = "pending"
    scanned = "scanned"  # формат GS1 локально валиден, но КМ ещё не проверена в ЧЗ (пакетная проверка по кнопке)
    valid = "valid"
    invalid = "invalid"
    ms_approved = "ms_approved"  # Марка явно включена в отгрузку МС после предупреждения
    duplicate = "duplicate"
    overflow = "overflow"  # сверх плана: визуально красный, но идёт в отгрузку
    unknown_product = "unknown_product"  # КМ валидна, но GTIN не найден ни в плане, ни в каталоге МС — нужно ручное сопоставление
    used_in_other_doc = "used_in_other_doc"  # код уже есть в другом документе того же типа — предупреждение, в МС не уходит


class User(Base):
    __tablename__ = "users"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email = Column(String(255), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    # Издание аккаунта: "ms_lite" — версия из каталога МойСклад (попап, урезанный набор
    # модулей), "full" — полная SaaS с входом через сайт. Гейтит доступ к инвентаризации,
    # контролю марок и ЭДО (см. require_full_edition). Существующие аккаунты — full.
    edition = Column(String(16), nullable=False, default="full", server_default="full")
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    integration = relationship("Integration", back_populates="user", uselist=False)
    organization_profiles = relationship(
        "OrganizationProfile", back_populates="user", cascade="all, delete-orphan"
    )
    workplaces = relationship("Workplace", back_populates="user", cascade="all, delete-orphan")
    documents = relationship("Document", back_populates="user")
    cz_logs = relationship("CzLog", back_populates="user")


class Integration(Base):
    __tablename__ = "integrations"
    __table_args__ = (UniqueConstraint("moysklad_account_id", "moysklad_app_id", name="uq_ms_installation"),)
    moysklad_app_id = Column(String(64), nullable=False, server_default="8fa85fbe-eae4-4445-a431-212f735ee9e5")

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, unique=True)
    moysklad_token = Column(Text, nullable=True)         # encrypted
    moysklad_account_id = Column(String(255), nullable=True)
    moysklad_account_name = Column(String(255), nullable=True)
    subscription_managed = Column(Boolean, nullable=False, default=False, server_default="false")
    subscription_active = Column(Boolean, nullable=False, default=False, server_default="false")
    subscription_tariff_id = Column(String(64), nullable=True)
    subscription_trial = Column(Boolean, nullable=False, default=False, server_default="false")
    subscription_expires_at = Column(DateTime(timezone=True), nullable=True)
    subscription_updated_at = Column(DateTime(timezone=True), nullable=True)
    cz_token = Column(Text, nullable=True)               # encrypted access_token from /auth/cert/
    cz_token_expires_at = Column(DateTime(timezone=True), nullable=True)
    cz_cert_thumbprint = Column(String(64), nullable=True)
    cz_cert_subject = Column(String(500), nullable=True)
    cz_auth_method = Column(String(16), nullable=False, default="mock", server_default="mock")
    cz_box_mode_enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    cz_inn = Column(String(12), nullable=True)           # ИНН участника оборота для тела документов ЧЗ
    # Товарные группы (pg) ЧЗ, которые маркирует этот клиент. Задаёт, какие группы
    # перебирать в True API (cises/info и т.п.). Пустой список → fallback на глобальный
    # settings.CZ_PRODUCT_GROUPS. Сужение перебора = меньше запросов в ЧЗ = быстрее скан.
    cz_product_groups = Column(JSONB, nullable=False, default=list, server_default="[]")
    # ЭДО Saby (СБИС) для раздела «Контроль марок»: логин/аккаунт + пароль (Fernet).
    # Сессия (sid) не хранится в БД — кэшируется в Redis (saby_sid:<user_id>).
    saby_login = Column(String(255), nullable=True)
    saby_password = Column(Text, nullable=True)          # encrypted
    saby_account = Column(String(64), nullable=True)     # НомерАккаунта (опц.)
    # Сервисная авторизация приложения (oauth/service → X-SBISAccessToken) — рекомендованный
    # способ для фоновой интеграции. app_client_id = «id подключения», ключи — Fernet.
    saby_app_client_id = Column(String(128), nullable=True)
    saby_app_secret = Column(Text, nullable=True)        # encrypted («защитный ключ»)
    saby_secret_key = Column(Text, nullable=True)        # encrypted (если требуется)
    # Курсор ленты СБИС.СписокИзменений для инкрементальной синхронизации ЭДО:
    # id/дата последнего обработанного события + id документа (см. project_mark_control_saby).
    saby_last_event_id = Column(String(64), nullable=True)
    saby_last_event_dt = Column(String(32), nullable=True)   # «ДД.ММ.ГГГГ ЧЧ.ММ.СС»
    saby_last_doc_id = Column(String(64), nullable=True)
    saby_synced_at = Column(DateTime(timezone=True), nullable=True)
    # Инвентаризация: карта «наши склады» — id складов МС периметра юрлица, по которым
    # берём учётный остаток для сверки с ЧЗ (мультиюрлицо: остаток МС по складу, а не по
    # юрлицу). Пустой список = все склады. См. ms_stock_snapshot / api/inventory.py.
    inventory_store_ids = Column(JSONB, nullable=False, default=list, server_default="[]")
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    user = relationship("User", back_populates="integration")


class OrganizationProfile(Base):
    """Юрлицо внутри одного аккаунта МойСклад.

    Vendor token остаётся в Integration (он общий для accountId), а секреты ЧЗ и
    настройки складского периметра изолируются здесь.
    """

    __tablename__ = "organization_profiles"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "moysklad_organization_id", name="uq_org_profile_user_ms_org"
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    moysklad_organization_id = Column(String(64), nullable=True, index=True)
    name = Column(String(500), nullable=False, default="Основное юрлицо")
    is_default = Column(Boolean, nullable=False, default=False, server_default="false")
    cz_token = Column(Text, nullable=True)
    cz_token_expires_at = Column(DateTime(timezone=True), nullable=True)
    cz_cert_thumbprint = Column(String(64), nullable=True)
    cz_cert_subject = Column(String(500), nullable=True)
    cz_auth_method = Column(String(16), nullable=False, default="mock", server_default="mock")
    cz_box_mode_enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    acceptance_cz_check_enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    cz_inn = Column(String(12), nullable=True)
    cz_product_groups = Column(JSONB, nullable=False, default=list, server_default="[]")
    inventory_store_ids = Column(JSONB, nullable=False, default=list, server_default="[]")
    customer_order_filters = Column(JSONB, nullable=False, default=list, server_default="[]")
    inventory_include_state_ids = Column(JSONB, nullable=False, default=list, server_default="[]")
    shipment_start_state_id = Column(UUID(as_uuid=True), nullable=True)
    customer_order_start_state_id = Column(UUID(as_uuid=True), nullable=True)
    shipment_timezone = Column(String(100), nullable=True)
    shipment_date_on_collection_start = Column(Boolean, nullable=False, default=False, server_default="false")
    shipment_sent_state_id = Column(UUID(as_uuid=True), nullable=True)
    customer_order_sent_state_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    user = relationship("User", back_populates="organization_profiles")
    workplaces = relationship(
        "Workplace", back_populates="organization_profile", cascade="all, delete-orphan"
    )


class Workplace(Base):
    """Физическое рабочее место: юрлицо + разрешённые склады."""

    __tablename__ = "workplaces"
    __table_args__ = (CheckConstraint("scan_mode IN ('com', 'tsd')", name="ck_workplace_scan_mode"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    organization_profile_id = Column(
        UUID(as_uuid=True), ForeignKey("organization_profiles.id"), nullable=False, index=True
    )
    name = Column(String(255), nullable=False)
    store_ids = Column(JSONB, nullable=False, default=list, server_default="[]")
    scan_mode = Column(String(8), nullable=False, default="com", server_default="com")
    is_default = Column(Boolean, nullable=False, default=False, server_default="false")
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    user = relationship("User", back_populates="workplaces")
    organization_profile = relationship("OrganizationProfile", back_populates="workplaces")


class TsdDevice(Base):
    """Авторизованный терминал сбора данных, привязанный к рабочему месту."""

    __tablename__ = "tsd_devices"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    workplace_id = Column(
        UUID(as_uuid=True), ForeignKey("workplaces.id"), nullable=False, index=True
    )
    name = Column(String(255), nullable=False, default="ТСД")
    allowed_modes = Column(JSONB, nullable=False, default=lambda: ["shipment"], server_default='["shipment"]')
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    last_seen_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    revoked_at = Column(DateTime(timezone=True), nullable=True)


class PhysicalCountSession(Base):
    __tablename__ = "physical_count_sessions"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    organization_profile_id = Column(UUID(as_uuid=True), ForeignKey("organization_profiles.id"), nullable=False, index=True)
    workplace_id = Column(UUID(as_uuid=True), ForeignKey("workplaces.id"), nullable=True)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id"), nullable=True, index=True)
    mode = Column(String(16), nullable=False)
    name = Column(String(500), nullable=False)
    status = Column(String(16), nullable=False, default="preparing")
    plan = Column(JSONB, nullable=False, default=list, server_default="[]")
    settings = Column(JSONB, nullable=False, default=dict, server_default="{}")
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    completed_at = Column(DateTime(timezone=True), nullable=True)


class PhysicalCountQuantity(Base):
    """Immutable absolute quantity entries, including explicit zero counts."""
    __tablename__ = 'physical_count_quantities'
    __table_args__ = (UniqueConstraint('session_id', 'request_id', name='uq_count_quantity_request'),
                     UniqueConstraint('session_id', 'product_key', 'revision', name='uq_count_quantity_revision'))
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id = Column(UUID(as_uuid=True), ForeignKey('physical_count_sessions.id', ondelete='CASCADE'), nullable=False, index=True)
    device_id = Column(UUID(as_uuid=True), ForeignKey('tsd_devices.id'), nullable=True)
    product_key = Column(String(128), nullable=False)
    quantity = Column(Numeric(18, 3), nullable=False)
    revision = Column(Integer, nullable=False)
    request_id = Column(UUID(as_uuid=True), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class PhysicalCountScan(Base):
    __tablename__ = "physical_count_scans"
    __table_args__ = (UniqueConstraint("session_id", "code_hash", name="uq_physical_count_code"),)
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id = Column(UUID(as_uuid=True), ForeignKey("physical_count_sessions.id", ondelete="CASCADE"), nullable=False, index=True)
    device_id = Column(UUID(as_uuid=True), ForeignKey("tsd_devices.id"), nullable=False)
    product_key = Column(String(128), nullable=False)
    code = Column(Text, nullable=False)
    code_hash = Column(String(64), nullable=False)
    quantity = Column(Numeric(18, 3), nullable=False)
    is_barcode = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class TsdDocumentSession(Base):
    """Сессия комплектации документа на конкретном ТСД."""

    __tablename__ = "tsd_document_sessions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    device_id = Column(
        UUID(as_uuid=True), ForeignKey("tsd_devices.id"), nullable=False, index=True
    )
    document_id = Column(
        UUID(as_uuid=True), ForeignKey("documents.id"), nullable=False, index=True
    )
    status = Column(String(16), nullable=False, default="active", server_default="active")
    started_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    last_seen_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    completed_at = Column(DateTime(timezone=True), nullable=True)


class TsdScanAction(Base):
    """Successful scan input by a terminal; barcode inputs are separate quantity increments."""
    __tablename__ = "tsd_scan_actions"
    __table_args__ = (Index("ix_tsd_scan_actions_undo", "device_id", "document_id", "created_at", "id",
                           postgresql_where=text("undone_at IS NULL AND scan_id IS NOT NULL")),)
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    device_id = Column(UUID(as_uuid=True), ForeignKey("tsd_devices.id"), nullable=False, index=True)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    scan_id = Column(UUID(as_uuid=True), ForeignKey("scans.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    undone_at = Column(DateTime(timezone=True), nullable=True)
    scan = relationship("Scan")


class OAuthState(Base):
    """Одноразовые state токены для OAuth CSRF защиты."""
    __tablename__ = "oauth_states"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    state = Column(String(128), unique=True, nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)


class Document(Base):
    __tablename__ = "documents"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    moysklad_id = Column(String(255), nullable=True, index=True)
    organization_profile_id = Column(
        UUID(as_uuid=True), ForeignKey("organization_profiles.id"), nullable=True, index=True
    )
    workplace_id = Column(UUID(as_uuid=True), ForeignKey("workplaces.id"), nullable=True)
    moysklad_organization_id = Column(String(64), nullable=True, index=True)
    moysklad_store_id = Column(String(64), nullable=True)
    moysklad_customer_order_id = Column(String(64), nullable=True, index=True)
    customer_order_name = Column(String(500), nullable=True)
    moysklad_name = Column(String(255), nullable=True)
    agent_name = Column(String(500), nullable=True)
    name = Column(String(500), nullable=False)
    kind = Column(
        Enum(DocumentKind),
        default=DocumentKind.demand,
        server_default=DocumentKind.demand.value,
        nullable=False,
    )
    status = Column(Enum(DocumentStatus), default=DocumentStatus.draft, nullable=False)
    processing_progress = Column(JSONB, nullable=True)
    # План сборки: массив объектов {gtin, product_id, product_name, expected_qty}.
    # Пустой массив = режим без плана (произвольная сборка).
    plan = Column(JSONB, nullable=False, default=list, server_default="[]")
    # Списание (loss): код выбранной причины вывода из оборота и id поданных в ЧЗ документов.
    writeoff_reason = Column(String(64), nullable=True)
    cz_doc_ids = Column(JSONB, nullable=True)
    # Приёмка (supply через загрузку УПД): выбранная товарная группа (молоко/табак/…).
    product_group = Column(String(64), nullable=True)
    # Реквизиты из шапки УПД для комментария поступления МС: {invoice_number, invoice_date}.
    upd_meta = Column(JSONB, nullable=True)
    # Причина неуспешной отправки в МС (напр. истёк токен ЧЗ) — показывается на
    # странице приёмки вместо ложного «МойСклад ещё обрабатывает».
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    user = relationship("User", back_populates="documents")
    scans = relationship("Scan", back_populates="document", cascade="all, delete-orphan")


class DocumentPackaging(Base):
    __tablename__ = 'document_packaging'
    __table_args__ = (UniqueConstraint('document_id', 'root_key', name='uq_document_packaging_root'),)
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id = Column(UUID(as_uuid=True), ForeignKey('documents.id', ondelete='CASCADE'), nullable=False, index=True)
    root_key = Column(Text, nullable=False)
    code = Column(Text, nullable=False)
    tree = Column(JSONB, nullable=True)
    fetched_at = Column(DateTime(timezone=True), nullable=True)
    error = Column(Text, nullable=True)


class Scan(Base):
    __tablename__ = "scans"
    __table_args__ = (
        UniqueConstraint("document_id", "code", name="ix_scans_document_code_unique"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id"), nullable=False, index=True)
    code = Column(Text, nullable=False)
    original_code = Column(Text, nullable=True)  # Input before Base64 decoding or confirmed serial recovery.
    gtin = Column(String(14), nullable=True)
    serial = Column(String(50), nullable=True)
    # Явный товар МС (UUID), если кладовщик выбрал строку вручную — приоритет при process.
    moysklad_product_id = Column(String(64), nullable=True)
    status = Column(Enum(ScanStatus), default=ScanStatus.pending, nullable=False)
    product_name = Column(String(500), nullable=True)
    error_message = Column(Text, nullable=True)
    # SSCC identity survives switching between transportpack and individual marks.
    is_box = Column(Boolean, nullable=False, default=False, server_default="false")
    box_expanded = Column(Boolean, nullable=False, default=False, server_default="false")
    box_quantity = Column(Integer, nullable=True)
    package_type = Column(String(16), nullable=True)
    # GROUP/BOX aggregate can be sent intact without becoming an SSCC transportpack.
    keep_aggregate = Column(Boolean, nullable=False, default=False, server_default="false")
    # Немаркированный товар: скан обычного штрихкода (EAN-13), не КМ. ЧЗ не вызывается,
    # box_quantity хранит накопленное кол-во (скан = +1). В МС пишется только quantity
    # позиции без trackingCode.
    is_barcode = Column(Boolean, nullable=False, default=False, server_default="false")
    # Состав агрегата (блок/групповая упаковка): КМ вложенных пачек из ЧЗ cises/info.
    # Composition alone does not change the write mode of an intact SSCC.
    child_codes = Column(JSONB, nullable=True)
    # Владелец и производитель КМ из ЧЗ (cises/info) — для отображения при проверке.
    owner_name = Column(String(500), nullable=True)
    producer_name = Column(String(500), nullable=True)
    # ИНН владельца марки (ЧЗ ownerInn) — сверка с владельцем подписи (Integration.cz_inn)
    # в отгрузке: несовпадение подсвечивается на фронте, но не блокирует.
    owner_inn = Column(String(12), nullable=True)
    # Марка выведена из оборота / заблокирована (ЧЗ markWithdraw) + причина. Подсветка +
    # предупреждение при отгрузке, но не блокирует (статус скана остаётся прежним).
    withdrawn = Column(Boolean, nullable=False, server_default="false")
    withdraw_reason = Column(String(200), nullable=True)
    scanned_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    verification = Column(JSONB, nullable=True)

    document = relationship("Document", back_populates="scans")


class MarkHistorySnapshot(Base):
    __tablename__ = 'mark_history_snapshots'
    __table_args__ = (UniqueConstraint('organization_profile_id', 'mark_key', name='uq_mark_history_profile_key'),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    organization_profile_id = Column(UUID(as_uuid=True), ForeignKey('organization_profiles.id', ondelete='CASCADE'), nullable=False)
    mark_key = Column(Text, nullable=False)
    lookup_code = Column(Text, nullable=False)
    current = Column(JSONB, nullable=True)
    events = Column(JSONB, nullable=True)
    info_checked_at = Column(DateTime(timezone=True), nullable=True)
    history_checked_at = Column(DateTime(timezone=True), nullable=True)
    requested_at = Column(DateTime(timezone=True), nullable=True)
    refresh_id = Column(UUID(as_uuid=True), nullable=True)
    refreshing = Column(Boolean, nullable=False, default=False, server_default='false')
    info_error = Column(Text, nullable=True)
    history_error = Column(Text, nullable=True)


class GtinProductMap(Base):
    """Запоминание соответствия GTIN → товар МС для приёмки по УПД.

    При ручном сопоставлении несмаппленного GTIN кладовщик выбирает товар —
    связка сохраняется здесь и применяется при следующих загрузках УПД того же
    пользователя (автоматический резолв до похода в каталог МС).
    """
    __tablename__ = "gtin_product_map"
    __table_args__ = (
        UniqueConstraint("user_id", "gtin", name="ix_gtin_product_map_user_gtin"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    gtin = Column(String(14), nullable=False)
    product_id = Column(String(64), nullable=False)
    product_name = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class GtinAuditRun(Base):
    __tablename__ = 'gtin_audit_runs'
    __table_args__ = (
        Index('uq_gtin_audit_active_user', 'user_id', unique=True,
              postgresql_where=text("status IN ('queued', 'running')")),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey('users.id'), nullable=False, index=True)
    status = Column(String(16), nullable=False, default='queued')
    phase = Column(String(32), nullable=False, default='queued')
    products_checked = Column(Integer, nullable=False, default=0)
    summary = Column(JSONB, nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class GtinAuditFinding(Base):
    __tablename__ = 'gtin_audit_findings'
    __table_args__ = (
        Index('ix_gtin_audit_findings_page', 'run_id', 'kind', 'priority', 'gtin'),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id = Column(UUID(as_uuid=True), ForeignKey('gtin_audit_runs.id', ondelete='CASCADE'), nullable=False)
    kind = Column(String(16), nullable=False)
    category = Column(String(40), nullable=False)
    priority = Column(Integer, nullable=False)
    gtin = Column(String(14), nullable=False)
    saved_product_id = Column(String(64), nullable=True)
    saved_product_name = Column(String(500), nullable=True)
    saved_card = Column(JSONB, nullable=True)
    candidates = Column(JSONB, nullable=False)
    search_text = Column(Text, nullable=False)


class GtinNameMap(Base):
    """База знаний «GTIN → наименование товара» из первичных XML УПД (ЭДО Saby).

    Имена из ЧЗ по кодам баланса вытащить не удалось (dispenser productName пуст,
    cises/info не находит коды без криптохвоста). Источники имён здесь: (1) каждый
    исходящий УПД несёт пару НаимТов↔GTIN — при синке ЭДО (edo_sync) сохраняем сюда
    (source=upd); (2) Национальный каталог (НК) — /inventory/enrich-names тянет карточку
    по GTIN и пишет имя (source=nk); (3) ручной ввод/сопоставление (manual/match).
    Инвентаризация (reconcile) берёт имя фолбэком после МС и ЧЗ. Отдельно от
    GtinProductMap: там product_id (МС) NOT NULL, а УПД/НК его не дают — здесь только
    имя. Пер-клиент (наименование поставщика/своё).
    """
    __tablename__ = "gtin_name_map"
    __table_args__ = (
        UniqueConstraint("user_id", "gtin", name="ix_gtin_name_map_user_gtin"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    gtin = Column(String(14), nullable=False)
    product_name = Column(String(500), nullable=False)
    source = Column(String(16), nullable=False, default="upd", server_default="upd")
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class GtinArchive(Base):
    """«Архив» несопоставимых GTIN в инвентаризации (пер-клиент).

    Часть позиций ЧЗ невозможно привязать к товару МС (карточка в МС удалена/архивна,
    товар снят с продажи), но при каждом снимке они снова всплывают в панели «Подбор
    товара МС по имени» и в списке «не сопоставлено», зашумляя работу. Кладовщик
    отправляет такой GTIN «в архив» — он перестаёт попадать в подбор/не сопоставленные,
    но остаётся виден в отдельной панели «Архивные» с возможностью вернуть обратно.
    product_name — снимок имени на момент архивации (для отображения в списке архива).
    """
    __tablename__ = "gtin_archive"
    __table_args__ = (
        UniqueConstraint("user_id", "gtin", name="ix_gtin_archive_user_gtin"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    gtin = Column(String(14), nullable=False)
    product_name = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class GtinPackaging(Base):
    """Public GTIN packaging facts only; no marks, owners or tenant mappings.

    UNIT=1, GROUP=2, BOX=4. Atomic bitwise OR preserves contradictory evidence
    across concurrent workers; a conflicting GTIN is never a fast-path UNIT.
    """
    __tablename__ = 'gtin_packaging'
    __table_args__ = (
        CheckConstraint('type_mask BETWEEN 1 AND 7', name='ck_gtin_packaging_type_mask'),
        CheckConstraint('observations > 0', name='ck_gtin_packaging_observations'),
    )

    gtin = Column(String(14), primary_key=True)
    type_mask = Column(Integer, nullable=False)
    observations = Column(Integer, nullable=False)
    last_source = Column(String(16), nullable=False)
    first_seen_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    last_seen_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class GtinPackagingFormat(Base):
    """Public CZ evidence scoped to a code format; never stores individual marks."""
    __tablename__ = 'gtin_packaging_formats'
    __table_args__ = (
        CheckConstraint('type_mask BETWEEN 1 AND 7', name='ck_packaging_format_mask'),
        CheckConstraint('observations > 0', name='ck_packaging_format_observations'),
    )
    gtin = Column(String(14), primary_key=True)
    code_format = Column(String(24), primary_key=True)
    type_mask = Column(Integer, nullable=False)
    observations = Column(Integer, nullable=False)
    last_quantity = Column(Integer, nullable=False)
    last_seen_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)


class GtinCzGroup(Base):
    """Кэш «GTIN → товарная группа ЧЗ (pg)» — засевается из trackingType карточки МС.

    Товарная группа — стабильное свойство самого GTIN (одинаково для всех клиентов),
    поэтому таблица ГЛОБАЛЬНАЯ (без user_id). Нужна, чтобы пакетная проверка марок
    (verify_document_task → check_codes) сразу знала правильную pg и не зависела от
    того, включил ли клиент нужную группу галочкой в настройках: раньше при отсутствии
    группы в списке ВСЕ коды получали «КМ/КИ не найден». Резолв: своя БД → МС
    (find_product_by_gtin.trackingType) → запись сюда. Только оптимизация/подсказка —
    при промахе перебор настроенных групп клиента всё равно проходит.
    """
    __tablename__ = "gtin_cz_group"

    gtin = Column(String(14), primary_key=True)
    product_group = Column(String(32), nullable=False)
    # Источник значения: ms (из trackingType карточки), cz (подтверждён ответом ЧЗ).
    source = Column(String(16), nullable=False, default="ms")
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class NkProduct(Base):
    """Кэш карточек Национального каталога (НК ЦРПТ) «GTIN → наименование/бренд».

    Товар в НК — свойство самого GTIN (одинаково для всех клиентов), поэтому таблица
    ГЛОБАЛЬНАЯ (без user_id), как gtin_cz_group. Публичный метод НК v3/product отдаёт
    карточку только по ОДНОМУ gtin за запрос, поэтому кэшируем агрессивно, включая
    НЕГАТИВЫ (found=False — GTIN нет в каталоге): без этого несопоставленные GTIN
    вызывали бы 404-шторм на каждой сверке/приёмке. Негативы перепроверяются по TTL
    (карточку могли завести позже). Наполняется nk_store.resolve_cards; в инвентаризации
    имена зеркалятся в gtin_name_map (source=nk), чтобы reconcile SQL их подхватил.
    """
    __tablename__ = "nk_product"

    gtin = Column(String(14), primary_key=True)
    found = Column(Boolean, nullable=False, default=False)
    good_name = Column(String(500), nullable=True)
    brand_name = Column(String(255), nullable=True)
    category = Column(String(255), nullable=True)
    fetched_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class OutgoingUpd(Base):
    """One immutable upload identity per shipment; saved before any Saby write."""
    __tablename__ = "outgoing_upds"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id = Column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, unique=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    status = Column(String(16), nullable=False, default="prepared")
    connection_key = Column(String(64), nullable=False)
    options = Column(JSONB, nullable=False)
    filename = Column(String(255), nullable=False)
    xml_text = Column(Text, nullable=False)
    xml_sha256 = Column(String(64), nullable=False)
    external_url = Column(Text, nullable=True)
    external_state = Column(String(200), nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class EdoDocument(Base):
    """Документ ЭДО (Saby) для контроля оборота марок — исходящие УПД/реализации.

    Синхронизируется из СБИС.СписокИзменений (курсор в Integration). Марки берём из
    первичного XML-вложения через upd_parser. Пер-клиент, дедуп по (user_id, external_id).
    """
    __tablename__ = "edo_documents"
    __table_args__ = (
        UniqueConstraint("user_id", "external_id", name="ix_edo_documents_user_external"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    provider = Column(String(16), nullable=False, default="saby", server_default="saby")
    external_id = Column(String(64), nullable=False)     # Документ.Идентификатор
    number = Column(String(64), nullable=True)
    doc_date = Column(String(16), nullable=True)          # «ДД.ММ.ГГГГ» как в Saby
    direction = Column(String(16), nullable=True)         # Исходящий/Входящий
    doc_type = Column(String(64), nullable=True)          # Регламент.Название («Реализация»)
    counterparty_inn = Column(String(12), nullable=True, index=True)
    counterparty_name = Column(String(500), nullable=True)
    state_code = Column(Integer, nullable=True)           # Состояние.Код
    state_name = Column(String(200), nullable=True)
    # Статус документа с маркированным товаром в ГИС МТ (Расширение.СостояниеМарк/ГосСистемы).
    mark_state = Column(JSONB, nullable=True)
    marks_parsed = Column(Boolean, nullable=False, default=False, server_default="false")
    # Имена по GTIN из позиций УПД уже извлечены в gtin_name_map (для инкрементального
    # backfill: повторный прогон не перекачивает уже обработанные документы).
    names_parsed = Column(Boolean, nullable=False, default=False, server_default="false")
    codes_total = Column(Integer, nullable=False, default=0, server_default="0")
    # Приёмка из ЭДО (входящие Поступления): ссылка на первичное вложение УПД и id
    # созданной по нему приёмки. accepted_document_id IS NULL → «новое, не принято»
    # (по этому считается бейдж новых входящих на странице приёмки).
    upd_link = Column(Text, nullable=True)
    accepted_document_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    marks = relationship("EdoMark", back_populates="document", cascade="all, delete-orphan")


class EdoMark(Base):
    """Код маркировки из исходящего УПД ЭДО. cis_canonical — для сверки с остатком ЧЗ."""
    __tablename__ = "edo_marks"
    __table_args__ = (
        UniqueConstraint("document_id", "cis_canonical", name="ix_edo_marks_doc_cis"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id = Column(UUID(as_uuid=True), ForeignKey("edo_documents.id"), nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    cis_raw = Column(Text, nullable=False)
    cis_canonical = Column(String(60), nullable=False, index=True)
    gtin = Column(String(14), nullable=True)

    document = relationship("EdoDocument", back_populates="marks")


class CzOwnerMark(Base):
    """Снимок остатка марок в ЧЗ (что числится за участником) — для сверки с ЭДО.

    Заполняется выгрузкой dispenser (FILTERED_CIS_REPORT). Пер-клиент, ключ —
    канонический CIS. Сверка: edo_marks ∩ cz_owner_marks по (user_id, cis_canonical)."""
    __tablename__ = "cz_owner_marks"
    __table_args__ = (
        UniqueConstraint("user_id", "cis_canonical", name="ix_cz_owner_marks_user_cis"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    cis_canonical = Column(String(60), nullable=False, index=True)
    gtin = Column(String(14), nullable=True)
    product_name = Column(String(500), nullable=True)   # наименование из ЧЗ (dispenser productName)
    status = Column(String(32), nullable=True)
    package_type = Column(String(16), nullable=True)
    product_group = Column(String(32), nullable=True)
    snapshot_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class MsStockSnapshot(Base):
    """Снимок учётного остатка МойСклада по маркированным товарам — для сверки с ЧЗ.

    Заполняется фоново (app/services/ms_stock.refresh_ms_stock) по «нашим складам»
    (Integration.inventory_store_ids). Только товары, чей GTIN присутствует в снимке ЧЗ
    (cz_owner_marks). Сверка: cz_owner_marks (агрегат по gtin) ↔ ms_stock_snapshot по
    (user_id, gtin). folder_* = группа товаров МС = «бренд» для среза инвентаризации."""
    __tablename__ = "ms_stock_snapshot"
    __table_args__ = (
        UniqueConstraint("user_id", "gtin", name="ix_ms_stock_snapshot_user_gtin"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    product_id = Column(String(64), nullable=False)      # МС product id
    gtin = Column(String(14), nullable=False, index=True)
    product_name = Column(String(500), nullable=True)
    folder_id = Column(String(64), nullable=True)         # группа товаров МС (productFolder id)
    folder_name = Column(String(500), nullable=True)      # «бренд» = имя/путь группы
    qty = Column(Numeric, nullable=False, default=0, server_default="0")
    store_breakdown = Column(JSONB, nullable=True)        # {склад: кол-во}
    snapshot_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class CzLog(Base):
    """Все запросы в Честный Знак — критично для отладки."""
    __tablename__ = "cz_logs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True, index=True)
    request_method = Column(String(10), nullable=False)
    request_url = Column(Text, nullable=False)
    request_body = Column(JSON, nullable=True)
    response_status = Column(Integer, nullable=True)
    response_body = Column(JSON, nullable=True)
    error = Column(Text, nullable=True)
    trace_id = Column(UUID(as_uuid=True), nullable=True, index=True)
    document_id = Column(UUID(as_uuid=True), nullable=True, index=True)
    original_code = Column(Text, nullable=True)
    duration_ms = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    user = relationship("User", back_populates="cz_logs")


class Incident(Base):
    __tablename__ = 'incidents'
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    fingerprint = Column(String(64), nullable=False, unique=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    document_id = Column(UUID(as_uuid=True), ForeignKey('documents.id', ondelete='CASCADE'), nullable=False, index=True)
    kind = Column(String(16), nullable=False)
    stage = Column(String(80), nullable=False)
    reason = Column(String(160), nullable=False)
    message = Column(Text, nullable=False)
    status = Column(String(16), nullable=False, default='open')
    occurrences = Column(Integer, nullable=False, default=1)
    trace_id = Column(UUID(as_uuid=True), nullable=False)
    app_version = Column(String(64), nullable=False)
    diagnostics = Column(JSONB, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    last_seen_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    resolved_at = Column(DateTime(timezone=True), nullable=True)


class MonitoringDelivery(Base):
    __tablename__ = 'monitoring_deliveries'
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id = Column(UUID(as_uuid=True), ForeignKey('incidents.id', ondelete='CASCADE'), nullable=True)
    payload = Column(JSONB, nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    delivered_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(String(160), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
