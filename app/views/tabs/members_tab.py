"""Members tab view."""

from typing import Optional

from PySide6.QtCore import (
    QEasingCurve,
    QParallelAnimationGroup,
    QPropertyAnimation,
    QTimer,
    Signal,
    Slot,
    QEvent,
    QRect,
    Qt,
)
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
from PySide6.QtGui import QPalette

from ...controllers.members_controller import MembersController
from ...controllers.new_subscription_controller import NewSubscriptionController
from ...core import container, get_logger
from ...viewmodels.members_state import (
    BasicInfoPayload,
    MemberDetailState,
    MemberListState,
    MemberSummary,
)
from ..dialogs.admin_password_dialog import AdminPasswordDialog
from ..dialogs.new_subscription_dialog import NewSubscriptionDialog
from ..dialogs.reschedule_standing_booking_dialog import RescheduleStandingBookingDialog
from ..widgets.pos_checkout_panel import PosCheckoutPanel
from .members.member_detail_card import MemberDetailCard
from .members.member_table_widget import MemberTableWidget
from ...utils.dialog_helpers import (
    show_confirmation,
    show_error,
    show_info,
    show_warning,
    show_yes_no_cancel,
)


logger = get_logger(__name__)


class MembersTab(QWidget):
    """Widget used to list and search gym members following MVC separation."""

    search_requested = Signal(str)
    member_selected = Signal(int)
    renew_members_requested = Signal(int)
    renewal_submitted = Signal(dict)

    def __init__(self) -> None:
        super().__init__()

        logger.info("Initializing MembersTab")

        try:
            members_service = container.get("members_service")
            standing_bookings_service = container.get("standing_bookings_service")
        except Exception as exc:  # pragma: no cover - defensive
            logger.error("Failed to retrieve services from container: %s", exc)
            raise

        self.controller = MembersController(members_service, standing_bookings_service, self)

        self.members_service = members_service
        self.standing_bookings_service = standing_bookings_service

        # Can this user run the POS checkout (Cobrar)? Socios itself is public.
        try:
            self._can_pos = bool(container.get("auth_service").has_capability("operate_pos"))
        except Exception:  # pragma: no cover - defensive
            self._can_pos = False
        self.checkout_panel: Optional[PosCheckoutPanel] = None

        self._state: MemberListState = self.controller.state()
        self._loading: bool = False
        self._card_visible: bool = False
        self._card_width: int = 480
        self._pending_delete_member_id: Optional[int] = None
        self._delete_in_progress: bool = False
        self._basic_update_in_progress: bool = False
        self._current_member_id: Optional[int] = None

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(350)
        self._search_timer.timeout.connect(self._perform_search)

        self._requested_search: Optional[str] = None

        self._build_ui()
        self._connect_signals()
        self._update_renew_button_visibility()

        # --- NUEVO: click-away global para cerrar panel fuera de tabla/tarjeta
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

        logger.info("Requesting initial members load")
        self.controller.load_members()

    # ------------------------------------------------------------------
    # UI setup
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        toolbar_layout = QHBoxLayout()
        search_label = QLabel("Buscar:")
        toolbar_layout.addWidget(search_label)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Nombre, telefono o email...")
        toolbar_layout.addWidget(self.search_input)

        toolbar_layout.addStretch()

        self.new_button = QPushButton("+ Nuevo Socio")
        self.new_button.setObjectName("primaryButton")
        toolbar_layout.addWidget(self.new_button)

        self.renew_button = QPushButton("Renovar suscripcion")
        self.renew_button.setObjectName("actionButton")
        self.renew_button.setEnabled(False)
        toolbar_layout.addWidget(self.renew_button)

        self.walkin_button = QPushButton("Venta de mostrador")
        self.walkin_button.setObjectName("actionButton")
        toolbar_layout.addWidget(self.walkin_button)

        # POS actions require the operate_pos capability. The alta is charged in
        # "Cobrar" too (like the renewal), so it needs the POS as well.
        if not self._can_pos:
            self.new_button.setVisible(False)
            self.renew_button.setVisible(False)
            self.walkin_button.setVisible(False)

        layout.addLayout(toolbar_layout)

        content_layout = QHBoxLayout()
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(10)

        self.member_table = MemberTableWidget(self)
        content_layout.addWidget(self.member_table, 1)

        self.side_card_container = QWidget(self)
        self.side_card_container.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        self.side_card_container.setMinimumWidth(0)
        self.side_card_container.setMaximumWidth(0)
        self.side_card_container.setVisible(False)

        side_card_layout = QVBoxLayout(self.side_card_container)
        side_card_layout.setContentsMargins(0, 0, 0, 0)
        side_card_layout.setSpacing(0)

        self.side_card_frame = QFrame(self.side_card_container)
        self.side_card_frame.setFrameShape(QFrame.Shape.StyledPanel)

        palette = QApplication.palette()
        background_color = palette.color(QPalette.ColorRole.Base).name()
        border_color = palette.color(QPalette.ColorRole.Mid).name()
        self.side_card_frame.setStyleSheet(
            f"#memberCardFrame {{background-color: {background_color}; "
            f"border: 1px solid {border_color}; border-radius: 8px;}}"
        )
        self.side_card_frame.setObjectName("memberCardFrame")
        self.side_card_frame.setFixedWidth(self._card_width)

        frame_layout = QVBoxLayout(self.side_card_frame)
        frame_layout.setContentsMargins(0, 0, 0, 0)
        frame_layout.setSpacing(0)

        # Right panel = sub-tabs "Perfil" (member card) + "Cobrar" (POS checkout).
        self.right_tabs = QTabWidget(self.side_card_frame)
        self.member_card = MemberDetailCard(self.right_tabs)
        self.right_tabs.addTab(self.member_card, "Perfil")
        if self._can_pos:
            self.checkout_panel = PosCheckoutPanel(self.right_tabs)
            self.right_tabs.addTab(self.checkout_panel, "Cobrar")
        frame_layout.addWidget(self.right_tabs)

        side_card_layout.addWidget(self.side_card_frame)
        content_layout.addWidget(self.side_card_container)
        layout.addLayout(content_layout)

        status_layout = QHBoxLayout()
        self.status_label = QLabel("0 socios")
        status_layout.addWidget(self.status_label)
        status_layout.addStretch()

        self.previous_page_button = QPushButton("Anterior")
        self.previous_page_button.setObjectName("actionButton")
        self.previous_page_button.setEnabled(False)
        status_layout.addWidget(self.previous_page_button)

        self.next_page_button = QPushButton("Siguiente")
        self.next_page_button.setObjectName("actionButton")
        self.next_page_button.setEnabled(False)
        status_layout.addWidget(self.next_page_button)

        layout.addLayout(status_layout)

        # Prepare animations
        self.side_card_opacity = QGraphicsOpacityEffect()
        self.side_card_frame.setGraphicsEffect(self.side_card_opacity)
        self.side_card_opacity.setOpacity(0.0)

        self.card_animation = QPropertyAnimation(self.side_card_container, b"maximumWidth")
        self.card_animation.setDuration(280)
        self.card_animation.setEasingCurve(QEasingCurve.Type.OutCubic)

        self.opacity_animation = QPropertyAnimation(self.side_card_opacity, b"opacity")
        self.opacity_animation.setDuration(280)
        self.opacity_animation.setEasingCurve(QEasingCurve.Type.OutCubic)

        self._card_animation_group = QParallelAnimationGroup(self)
        self._card_animation_group.addAnimation(self.card_animation)
        self._card_animation_group.addAnimation(self.opacity_animation)

    def _connect_signals(self) -> None:
        self.search_input.textChanged.connect(self._on_search_text_changed)
        self.new_button.clicked.connect(self._on_new_member_clicked)
        self.renew_button.clicked.connect(self._on_renew_clicked)
        self.walkin_button.clicked.connect(self._on_walkin_clicked)
        # The toolbar "Renovar suscripción" is redundant with the in-panel
        # "Renovar membresía" while on "Cobrar" -> hide it there, show it on "Perfil".
        self.right_tabs.currentChanged.connect(self._on_right_tab_changed)
        if self.checkout_panel is not None:
            self.checkout_panel.sale_completed.connect(self._on_checkout_sale_completed)

        self.member_table.selection_changed.connect(self._on_table_selection_changed)
        self.member_table.activated.connect(self._on_table_activated)
        self.previous_page_button.clicked.connect(self.controller.previous_page)
        self.next_page_button.clicked.connect(self.controller.next_page)

        self.member_card.save_requested.connect(self._on_basic_info_save_requested)
        self.member_card.delete_requested.connect(self._on_delete_requested)
        self.member_card.edit_mode_changed.connect(self._on_edit_mode_changed)
        self.member_card.reschedule_requested.connect(self._on_reschedule_requested)

        self.controller.state_changed.connect(self._on_state_changed)
        self.controller.loading_changed.connect(self._on_loading_changed)
        self.controller.error_occurred.connect(self._on_error)

        self.controller.basic_info_update_started.connect(self._on_basic_info_update_started)
        self.controller.basic_info_update_succeeded.connect(self._on_basic_info_update_succeeded)
        self.controller.basic_info_update_failed.connect(self._on_basic_info_update_failed)

        self.controller.delete_started.connect(self._on_delete_started)
        self.controller.delete_succeeded.connect(self._on_delete_succeeded)
        self.controller.delete_failed.connect(self._on_delete_failed)
        self.controller.delete_finished.connect(self._on_delete_finished)

    # ------------------------------------------------------------------
    # Controller callbacks
    # ------------------------------------------------------------------
    @Slot(object)
    def _on_state_changed(self, state: MemberListState) -> None:
        logger.debug("MembersTab received state update with %s members", len(state.members))
        previous_id = self._current_member_id if self._current_member_id else None
        self._state = state

        # Repopulate + re-select with the table's signals blocked. Otherwise
        # populate()/select_member() emit a transient selection_changed(None)
        # followed by selection_changed(member); that cascade would wipe the
        # checkout member and double-reset the cart on *every* list refresh
        # (search keystroke, pagination, post-sale refresh, etc.). We reconcile
        # the side card + checkout panel explicitly below instead.
        self.member_table.blockSignals(True)
        try:
            self.member_table.populate(state.members)
            restored_summary: Optional[MemberSummary] = None
            if previous_id:
                if self.member_table.select_member(previous_id):
                    restored_summary = next(
                        (item for item in state.members if item.member_id == previous_id),
                        None,
                    )
            else:
                self.member_table.select_member(None)
        finally:
            self.member_table.blockSignals(False)

        if previous_id:
            if restored_summary is not None:
                # Re-sync the active socio. Because the checkout still holds the
                # same member id, set_member() is a no-op for the cart (no
                # _reset_sale), so the sale is preserved across the refresh.
                self._apply_member_selection(restored_summary, reset_tab_on_clear=False)
            else:
                logger.info(
                    "selected member not present after state refresh -> clearing selection/card member_id=%s",
                    previous_id,
                )
                # Incidental clear (socio filtered out by the search): also clears
                # the checkout panel (set_member(None)), but reset_tab_on_clear=False
                # preserves the active "Cobrar" tab so selecting the searched socio
                # next stays on Cobrar instead of collapsing to Perfil.
                self._apply_member_selection(None, reset_tab_on_clear=False)

        self._update_status_label(state)
        self._update_action_buttons()

    @Slot(bool)
    def _on_loading_changed(self, loading: bool) -> None:
        self._loading = loading
        if self._basic_update_in_progress:
            self.member_table.setEnabled(False)
            self.search_input.setEnabled(False)
            self.new_button.setEnabled(False)
            self.renew_button.setEnabled(False)
            self.previous_page_button.setEnabled(False)
            self.next_page_button.setEnabled(False)
            if loading:
                self.status_label.setText("Guardando cambios...")
            else:
                self._update_action_buttons()
                self._update_status_label(self._state)
            return

        # Mantener el buscador habilitado durante las cargas para no perder el foco al tipear.
        # Solo se deshabilita cuando la tarjeta está en modo edición.
        self.search_input.setEnabled(not self.member_card.is_editing())
        self.new_button.setEnabled(not loading)
        self.member_table.setEnabled(not loading and not self.member_card.is_editing())
        if loading:
            self.renew_button.setEnabled(False)
            self.previous_page_button.setEnabled(False)
            self.next_page_button.setEnabled(False)
            self.status_label.setText("Cargando socios...")
        else:
            self._update_action_buttons()
            self._update_status_label(self._state)

    @Slot(str)
    def _on_error(self, message: str) -> None:
        show_warning(self, message or "No se pudieron cargar los socios.", title="Socios")

    @Slot(int)
    def _on_basic_info_update_started(self, member_id: int) -> None:  # noqa: ARG002
        self._basic_update_in_progress = True
        self.member_card.set_loading(True)
        self.member_table.setEnabled(False)
        self.search_input.setEnabled(False)
        self.new_button.setEnabled(False)
        self.renew_button.setEnabled(False)
        self.previous_page_button.setEnabled(False)
        self.next_page_button.setEnabled(False)

    @Slot(object, str)
    def _on_basic_info_update_succeeded(self, summary: MemberSummary, message: str) -> None:
        self.member_card.set_loading(False)
        is_member_visible = any(item.member_id == summary.member_id for item in self._state.members)

        if is_member_visible:
            self.member_table.upsert_member(summary)
            selected = self.member_table.select_member(summary.member_id)
            self.member_card.set_state(MemberDetailState.from_summary(summary))
            if selected and summary.member_id:
                self._current_member_id = summary.member_id
                self.member_selected.emit(summary.member_id)
                self._show_member_card()
        else:
            logger.info(
                "save success with member outside current dataset -> refresh requested member_id=%s",
                summary.member_id,
            )
            self._current_member_id = None
            self.member_selected.emit(-1)
            self.member_card.reset()
            self.member_table.select_member(None)
            self._hide_member_card()
            self.controller.refresh_members()

        self._basic_update_in_progress = False
        self.member_table.setEnabled(not self._loading and not self.member_card.is_editing() and not self._delete_in_progress)
        self.search_input.setEnabled(not self._loading and not self.member_card.is_editing())
        self.new_button.setEnabled(not self._loading and not self._delete_in_progress)
        self._update_action_buttons()
        if message:
            show_info(self, message, title="Editar socio")

    @Slot(str)
    def _on_basic_info_update_failed(self, message: str) -> None:
        self.member_card.set_loading(False)
        self._basic_update_in_progress = False
        self.member_table.setEnabled(not self._loading and not self.member_card.is_editing() and not self._delete_in_progress)
        self.search_input.setEnabled(not self._loading and not self.member_card.is_editing())
        self.new_button.setEnabled(not self._loading and not self._delete_in_progress)
        show_error(self, message, title="Editar socio")
        self._update_action_buttons()

    @Slot(int)
    def _on_delete_started(self, member_id: int) -> None:  # noqa: ARG002
        self._delete_in_progress = True
        self.member_card.set_loading(True)
        self.member_table.setEnabled(False)
        self.search_input.setEnabled(False)
        self.new_button.setEnabled(False)
        self.renew_button.setEnabled(False)
        self.previous_page_button.setEnabled(False)
        self.next_page_button.setEnabled(False)
        self.status_label.setText("Eliminando socio...")

    @Slot(int, str)
    def _on_delete_succeeded(self, member_id: int, message: str) -> None:
        logger.info("Member %s deleted", member_id)
        show_info(self, message or "Socio eliminado correctamente.", title="Eliminar socio")
        if self._current_member_id == member_id:
            self._current_member_id = None
            self.member_card.reset()
            self.right_tabs.setCurrentIndex(0)  # deliberate removal -> Perfil next
            self._hide_member_card()
        self.member_table.remove_member(member_id)
        self.controller.refresh_members()

    @Slot(int, str)
    def _on_delete_failed(self, member_id: int, message: str) -> None:  # noqa: ARG002
        show_error(self, message or "Hubo un error al eliminar al socio.", title="Eliminar socio")

    @Slot(int)
    def _on_delete_finished(self, member_id: int) -> None:  # noqa: ARG002
        self._delete_in_progress = False
        self.member_card.set_loading(False)
        controls_available = not self._loading and not self._basic_update_in_progress
        self.member_table.setEnabled(controls_available and not self.member_card.is_editing())
        self.search_input.setEnabled(controls_available and not self.member_card.is_editing())
        self.new_button.setEnabled(controls_available)
        self._update_action_buttons()
        if not self._loading:
            self._update_status_label(self._state)

    # ------------------------------------------------------------------
    # UI Callbacks
    # ------------------------------------------------------------------
    @Slot(str)
    def _on_search_text_changed(self, text: str) -> None:
        self.search_requested.emit(text)
        self._requested_search = text.strip() or None
        self._search_timer.start()

    @Slot()
    def _perform_search(self) -> None:
        logger.debug("Performing search with criteria: %s", self._requested_search)
        self.controller.load_members(self._requested_search, offset=0)

    @Slot(object)
    def _on_table_selection_changed(self, summary: Optional[MemberSummary]) -> None:
        # Deliberate deselection (click-away / Esc / empty-area click) -> reset to
        # "Perfil" for the next fresh open. Selecting a socio keeps whatever sub-tab
        # is active so an open "Cobrar" panel doesn't collapse.
        self._apply_member_selection(summary, reset_tab_on_clear=True)

    def _apply_member_selection(
        self, summary: Optional[MemberSummary], *, reset_tab_on_clear: bool
    ) -> None:
        """Single entry point for "the active socio changed".

        Keeps the three places that hold member context in sync: the internal
        ``_current_member_id``, the side card (Perfil), and the checkout panel
        (Cobrar). Routing every change through here stops the checkout's
        ``_current_member`` from desyncing whenever the table selection is reset
        programmatically (list refresh, pagination, post-sale reload, ...).

        Selecting a socio never forces a sub-tab: ``self.right_tabs`` keeps its
        current index even while the card is hidden, so an open "Cobrar" panel
        survives socio changes and searches. ``reset_tab_on_clear`` only applies
        to the cleared (``summary is None``) branch: a *deliberate* close
        (click-away / Esc / deselect) resets to "Perfil" for the next fresh open,
        while an *incidental* clear during a list refresh (socio filtered out by
        the search) passes False so the active tab is preserved.
        """
        if summary is None:
            self._current_member_id = None
            self.member_selected.emit(-1)
            self.member_card.reset()
            if self.checkout_panel is not None:
                self.checkout_panel.set_member(None)
            if reset_tab_on_clear:
                self.right_tabs.setCurrentIndex(0)  # deliberate close -> Perfil next
            self._hide_member_card()
            self._update_action_buttons()
            return

        self._current_member_id = summary.member_id
        self._pending_delete_member_id = summary.member_id
        self.member_selected.emit(summary.member_id)

        self.member_card.set_state(MemberDetailState.from_summary(summary))
        if self.checkout_panel is not None:
            # MemberSummary exposes these as normalized fields; do NOT reach into
            # summary.source (it's a Member dataclass on the list path, not a dict).
            self.checkout_panel.set_member({
                "id": summary.member_id,  # PosMembershipLineDialog/_on_charge use "id"
                "full_name": summary.full_name,
                "email": summary.email,
                "phone_number": summary.phone_number,
            })
            # No forced tab switch: keep the active sub-tab so "Cobrar" persists
            # across socio changes/searches (reset to Perfil happens only on a
            # deliberate close, in the cleared branch above).
        self._show_member_card()
        self._update_action_buttons()

    @Slot(object)
    def _on_table_activated(self, summary: Optional[MemberSummary]) -> None:
        if summary is None:
            return
        logger.info("Member double-clicked: %s", summary.member_id)

    @Slot(int, object)
    def _on_basic_info_save_requested(self, member_id: int, payload: BasicInfoPayload) -> None:
        logger.info("Submitting basic info update for member_id=%s", member_id)
        self.controller.update_basic_info(member_id, payload)

    @Slot(int)
    def _on_delete_requested(self, member_id: int) -> None:
        dialog = AdminPasswordDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        admin_password = getattr(dialog, "password", "")
        if not admin_password:
            show_warning(self, "La contrasena de administrador es obligatoria.", title="Eliminar socio")
            return

        self._pending_delete_member_id = member_id
        self.controller.delete_member(member_id, admin_password)

    @Slot(bool)
    def _on_edit_mode_changed(self, editing: bool) -> None:
        logger.info("MembersTab edit mode changed: editing=%s member_id=%s", editing, self._current_member_id)
        if self._basic_update_in_progress:
            self.member_table.setEnabled(False)
            self.search_input.setEnabled(False)
            self.new_button.setEnabled(False)
            self.renew_button.setEnabled(False)
            return

        controls_available = not editing and not self._loading and not self._delete_in_progress
        self.member_table.setEnabled(controls_available)
        self.search_input.setEnabled(not editing and not self._loading)
        self.new_button.setEnabled(controls_available)
        if editing:
            self.renew_button.setEnabled(False)
        else:
            self._update_action_buttons()

    @Slot()
    def _on_renew_clicked(self) -> None:
        """Route renovación through the POS checkout (ticket -> caja + print).

        Expands the side card if it is collapsed and jumps straight to "Cobrar"
        with the member's renewal pre-filled (plan/clase/asiento) by start_renewal.
        No confirmation modal: this is a direct shortcut into the renewal flow.
        """
        if self._loading or self._current_member_id is None or self.checkout_panel is None:
            return
        self._show_member_card()  # expand immediately if the panel was collapsed
        self.right_tabs.setCurrentWidget(self.checkout_panel)
        self.checkout_panel.start_renewal()

    @Slot()
    def _on_new_member_clicked(self) -> None:
        """Route the alta through the POS checkout, exactly like the renewal.

        The dialog only collects the socio + plan/clase/lugar and returns a
        ``membership_new`` line; the charge happens in "Cobrar" (``createSale``),
        which asks to open the caja for cash, ties the sale to the open caja and
        makes it show in the corte. The new socio has no id until the sale
        commits, so the cart starts without a socio and the backend links the
        ticket to the person it creates.
        """
        if self._loading or self.checkout_panel is None:
            return
        if self.checkout_panel.has_cart_items() and not show_confirmation(
            self,
            "Hay un cobro en curso en «Cobrar».\n\n"
            "¿Descartarlo para registrar el alta del nuevo socio?",
            title="Nuevo socio",
            ok_text="Descartar y continuar",
        ):
            return

        controller = NewSubscriptionController(
            members_service=self.members_service,
            standing_bookings_service=self.standing_bookings_service,
            parent=self,
        )
        try:
            dialog = NewSubscriptionDialog(controller=controller, parent=self)
            line = dialog.get_line() if dialog.exec() else {}
        finally:
            controller.cleanup()
            controller.deleteLater()
        if not line:
            return

        self.member_table.clearSelection()  # -> _apply_member_selection(None)
        self.checkout_panel.set_member(None)
        self.checkout_panel.start_new_member_sale(line)
        self._show_member_card()
        self.right_tabs.setCurrentWidget(self.checkout_panel)
        self._update_action_buttons()

    @Slot(int)
    def _on_reschedule_requested(self, member_id: int) -> None:
        if self._loading or member_id <= 0:
            return

        summary = self.member_table.current_summary()
        if summary is None or summary.member_id != member_id:
            summary = next((item for item in self._state.members if item.member_id == member_id), None)

        if summary is None:
            show_warning(self, "No se pudo cargar el socio seleccionado.", title="Cambiar clase")
            return

        detail = MemberDetailState.from_summary(summary)
        if detail.standing_booking is None:
            show_warning(self, "Este socio no tiene un horario fijo activo.", title="Cambiar clase")
            return

        dialog = RescheduleStandingBookingDialog(
            member_id=member_id,
            member_name=detail.full_name,
            standing_template_id=detail.standing_booking.template_id,
            membership_start=detail.membership.start_date,
            membership_end=detail.membership.end_date,
            membership_remaining_days=detail.membership.remaining_days,
            standing_bookings_service=self.standing_bookings_service,
            parent=self,
        )

        dialog.exec()

    @Slot()
    def _on_walkin_clicked(self) -> None:
        """Open the checkout for a walk-in sale (no member, person_id=None).

        The button label ("Venta de mostrador") is ambiguous: a user with a
        socio selected may expect to charge that socio. So when a socio IS
        selected we ask first instead of silently discarding the selection.
        """
        if self.checkout_panel is None:
            return

        if self._current_member_id is not None:
            summary = self.member_table.current_summary()
            member_name = (summary.full_name if summary else "") or "el socio seleccionado"
            choice = show_yes_no_cancel(
                self,
                (
                    f"Tienes seleccionado a «{member_name}».\n\n"
                    "• Sí: iniciar una venta de mostrador SIN socio.\n"
                    f"• No: cobrar a «{member_name}».\n"
                    "• Cancelar: no hacer nada."
                ),
                title="Venta de mostrador",
            )
            if choice == "cancel":
                return
            if choice == "no":
                # Keep the selected socio and route straight to charging them.
                self._show_member_card()
                self.right_tabs.setCurrentWidget(self.checkout_panel)
                return
            # choice == "yes" -> fall through to the walk-in reset below.

        self.member_table.clearSelection()  # -> _on_table_selection_changed(None)
        self.checkout_panel.set_member(None)
        self.checkout_panel.reset()
        self._show_member_card()
        self.right_tabs.setCurrentWidget(self.checkout_panel)
        self._update_action_buttons()

    @Slot(object)
    def _on_checkout_sale_completed(self, sale) -> None:
        """Refresh the member after a POS sale so the renewed plan/end date shows."""
        member_id = self._current_member_id
        if member_id:
            self.controller.get_member_detail(member_id)
        if self._requested_search:
            QTimer.singleShot(100, self._perform_search)
        else:
            QTimer.singleShot(100, self.controller.refresh_members)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape and self.member_card.is_editing():
            logger.info("MembersTab fallback ESC cancel triggered for member_id=%s", self._current_member_id)
            self.member_card.cancel_edit()
            event.accept()
            return
        super().keyPressEvent(event)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _update_status_label(self, state: MemberListState) -> None:
        if state.total <= 0:
            self.status_label.setText("0 socios")
        else:
            self.status_label.setText(
                f"{state.visible_start}-{state.visible_end} de {state.total} socios"
            )
        self._update_pagination_buttons()

    def _update_action_buttons(self) -> None:
        has_selection = self._current_member_id is not None
        controls_locked = self._loading or self._delete_in_progress or self._basic_update_in_progress
        can_edit = has_selection and not controls_locked
        self.member_card.set_actions_enabled(can_edit, can_edit)
        self.renew_button.setEnabled(has_selection and not controls_locked and not self.member_card.is_editing())
        self._update_pagination_buttons()

    @Slot(int)
    def _on_right_tab_changed(self, index: int) -> None:  # noqa: ARG002
        self._update_renew_button_visibility()

    def _update_renew_button_visibility(self) -> None:
        """Hide the toolbar "Renovar suscripción" while on "Cobrar".

        On the "Cobrar" tab the in-panel "Renovar membresía" already covers the
        action, so the toolbar shortcut is redundant there. It stays visible on
        "Perfil" (only when POS is allowed) as the one-click entry into a renewal.
        """
        on_cobrar = (
            self.checkout_panel is not None
            and self.right_tabs.currentWidget() is self.checkout_panel
        )
        self.renew_button.setVisible(self._can_pos and not on_cobrar)

    def _update_pagination_buttons(self) -> None:
        controls_locked = (
            self._loading
            or self._delete_in_progress
            or self._basic_update_in_progress
            or self.member_card.is_editing()
        )
        self.previous_page_button.setEnabled(not controls_locked and self._state.has_previous)
        self.next_page_button.setEnabled(not controls_locked and self._state.has_next)

    def _show_member_card(self) -> None:
        if self._card_visible:
            return

        self.side_card_container.setVisible(True)
        self.card_animation.stop()
        self.opacity_animation.stop()
        self.card_animation.setStartValue(self.side_card_container.maximumWidth())
        self.card_animation.setEndValue(self._card_width)
        self.opacity_animation.setStartValue(self.side_card_opacity.opacity())
        self.opacity_animation.setEndValue(1.0)
        self._card_animation_group.start()
        self._card_visible = True

    def _hide_member_card(self) -> None:
        if not self._card_visible:
            return

        self.card_animation.stop()
        self.opacity_animation.stop()
        self.card_animation.setStartValue(self.side_card_container.maximumWidth())
        self.card_animation.setEndValue(0)
        self.opacity_animation.setStartValue(self.side_card_opacity.opacity())
        self.opacity_animation.setEndValue(0.0)
        self._card_animation_group.start()
        # Guarded finalize: if _show ran again within the animation window, don't hide.
        QTimer.singleShot(280, self._finalize_hide)
        self._card_visible = False

    def _finalize_hide(self) -> None:
        if not self._card_visible:
            self.side_card_container.setVisible(False)

    # ------------------------------------------------------------------
    # Click-away global para to close panel
    # ------------------------------------------------------------------
    def eventFilter(self, obj, event):
        # Sólo actuamos con panel visible
        if event.type() == QEvent.Type.MouseButtonPress and self._card_visible:
            # Nos interesan los eventos que ocurren dentro de este tab
            if isinstance(obj, QWidget) and self.isAncestorOf(obj):
                # Punto global del click (Qt6 -> QPointF, Qt5 -> QPoint)
                if hasattr(event, 'globalPosition'):
                    global_pt = event.globalPosition().toPoint()  # Llama al método y convierte a QPoint
                else:
                    global_pt = event.globalPos()  # Fallback para Qt5

                def global_rect(w: QWidget) -> QRect:
                    r = w.rect()
                    tl = w.mapToGlobal(r.topLeft())
                    br = w.mapToGlobal(r.bottomRight())
                    return QRect(tl, br)

                in_card = global_rect(self.side_card_frame).contains(global_pt)
                in_table = global_rect(self.member_table.viewport()).contains(global_pt)

                # Si estamos editando y el click cae fuera de la tarjeta,
                # cancelar edición de forma explícita para evitar estados bloqueados.
                if self.member_card.is_editing() and not in_card:
                    logger.info(
                        "Click-away detected while editing; cancelling edit for member_id=%s",
                        self._current_member_id,
                    )
                    self.member_card.cancel_edit()
                    return False

                # No cerrar si estamos cobrando: un clic en zona muerta no debe
                # borrar una venta en curso.
                on_checkout = (
                    self.checkout_panel is not None
                    and self.right_tabs.currentWidget() is self.checkout_panel
                )
                # Clic fuera de la tabla y fuera del panel -> cerrar
                if not in_card and not in_table and not on_checkout:
                    self.member_table.clearSelection()
                    self._hide_member_card()
                    return False  # dejamos que otros manejen el evento

        return super().eventFilter(obj, event)

    def closeEvent(self, event):
        """Limpia el event filter al cerrar el widget."""
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        super().closeEvent(event)
