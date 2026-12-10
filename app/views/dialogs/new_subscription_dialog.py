"""Alta de socio como línea del POS.

El formulario conserva todo lo que elegía el alta de siempre (plan, fecha de
inicio, clase de horario fijo, lugar/bici y clase del pase diario), pero ya NO
registra nada por su cuenta: al aceptar deja lista una línea ``membership_new``
(``get_line``) que el panel "Cobrar" agrega al ticket. El cobro pasa entonces por
``createSale`` igual que la renovación (ver PosRenewalLineDialog): pide abrir la
caja para cobrar en efectivo, la venta queda ligada a la caja abierta y entra al
corte. Antes el alta llamaba ``createMemberEnrollment`` y el pago quedaba fuera
de la caja.

- Weekday NO es input: se calcula la primera ocurrencia a partir de la fecha de
  inicio + el weekday de la clase.
- Se recargan los lugares cuando cambia la fecha o la clase.
"""

from typing import Any, Dict, Optional

from PySide6.QtCore import QDate, QTimer, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDateEdit,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QVBoxLayout,
)

from ...core.logging import get_logger
from ...models.base import MembershipPlan, Seat
from ...controllers.new_subscription_controller import NewSubscriptionController as Controller
from ...utils.qt_helpers import configure_amount_input
from .base_subscription_dialog import BaseSubscriptionDialog, AMOUNT_MAXIMUM
from ...utils.dialog_helpers import show_error, show_warning

logger = get_logger(__name__)


class NewSubscriptionUIText:
    WINDOW_TITLE = "Alta de nuevo socio"
    GROUP_TITLE = "Datos del alta"
    NAME_LABEL = "Nombre"
    EMAIL_LABEL = "Correo electrónico"
    WHATSAPP_LABEL = "WhatsApp"
    PLAN_LABEL = "Plan"
    CLASS_LABEL = "Clase (horario fijo)"
    START_DATE_LABEL = "Fecha de inicio"
    AMOUNT_LABEL = "Monto"
    CHARGE_HINT = "El cobro se hace en «Cobrar»: ahí eliges el método de pago."
    ACCEPT_TEXT = "Agregar al cobro"
    CANCEL_TEXT = "Cancelar"
    ERROR_TITLE = "Alta de socio"


class NewSubscriptionDialog(BaseSubscriptionDialog):
    def __init__(
        self,
        controller: Controller,
        parent=None,
    ) -> None:
        self.controller = controller
        self._line: Optional[Dict[str, Any]] = None
        super().__init__(parent)

        self.setWindowTitle(NewSubscriptionUIText.WINDOW_TITLE)
        self.setModal(True)
        self.setMinimumWidth(560)

        self._build_ui()
        self._connect_signals()

        # Dispara carga asíncrona leve para no congelar UI
        QTimer.singleShot(100, self._initial_load)

    # ---------------------------
    # UI Building
    # ---------------------------
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        self.register_group = QGroupBox(NewSubscriptionUIText.GROUP_TITLE)
        form = QFormLayout(self.register_group)
        form.setFormAlignment(Qt.AlignmentFlag.AlignTop)

        # Basic data
        self.name_input = QLineEdit()
        self.email_input = QLineEdit()
        self.email_input.setPlaceholderText("ejemplo@correo.com")
        self.whatsapp_input = QLineEdit()
        self.whatsapp_input.setPlaceholderText("5512345678")
        form.addRow(NewSubscriptionUIText.NAME_LABEL, self.name_input)
        form.addRow(NewSubscriptionUIText.EMAIL_LABEL, self.email_input)
        form.addRow(NewSubscriptionUIText.WHATSAPP_LABEL, self.whatsapp_input)

        # Plan
        self.plan_combo = QComboBox()
        form.addRow(NewSubscriptionUIText.PLAN_LABEL, self.plan_combo)

        # Start date
        self.start_date = QDateEdit(QDate.currentDate())
        self.start_date.setCalendarPopup(True)
        form.addRow(NewSubscriptionUIText.START_DATE_LABEL, self.start_date)

        # Class (horario fijo)
        self.class_combo = QComboBox()
        form.addRow(NewSubscriptionUIText.CLASS_LABEL, self.class_combo)

        # Asiento (solo visible si la clase lo requiere)
        self.seat_label = QLabel("Lugar")
        self.seat_combo = QComboBox()
        self.seat_label.setVisible(False)
        self.seat_combo.setVisible(False)
        self.seat_combo.setEnabled(False)
        form.addRow(self.seat_label, self.seat_combo)

        # Monto (el método de pago se elige en "Cobrar", donde también se valida la caja)
        self.amount_input = QDoubleSpinBox()
        configure_amount_input(self.amount_input, AMOUNT_MAXIMUM)
        form.addRow(NewSubscriptionUIText.AMOUNT_LABEL, self.amount_input)

        hint = QLabel(NewSubscriptionUIText.CHARGE_HINT)
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #888888; font-size: 11px;")
        form.addRow(hint)

        layout.addWidget(self.register_group)

        # Botones
        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok
        )
        self.accept_button = self.button_box.button(QDialogButtonBox.StandardButton.Ok)
        self.accept_button.setText(NewSubscriptionUIText.ACCEPT_TEXT)
        self.cancel_button = self.button_box.button(QDialogButtonBox.StandardButton.Cancel)
        self.cancel_button.setText(NewSubscriptionUIText.CANCEL_TEXT)
        layout.addWidget(self.button_box)

    def _connect_signals(self) -> None:
        # Botones
        self.button_box.accepted.connect(self._on_accept)
        self.button_box.rejected.connect(self.reject)

        # Combos y fecha - use base class handlers
        self.plan_combo.currentIndexChanged.connect(self._on_plan_changed)
        self.class_combo.currentIndexChanged.connect(self._on_class_changed)
        self.start_date.dateChanged.connect(self._on_date_changed)

        # Controller signals - use base class handlers where possible
        self.controller.plans_loaded.connect(self._on_plans_loaded)
        self.controller.plans_error.connect(self._on_plans_error)

        # Use timeslot groups instead of individual templates
        if hasattr(self.controller.subscription_service, 'timeslot_groups_loaded'):
            self.controller.subscription_service.timeslot_groups_loaded.connect(self._on_timeslot_groups_loaded)

        self.controller.class_templates_error.connect(self._on_class_templates_error)
        self.controller.seats_loaded.connect(self._on_seats_loaded)
        self.controller.seats_error.connect(self._on_seats_error)

    def _initial_load(self) -> None:
        """Load initial data for the dialog."""
        self.controller.load_membership_plans()
        if hasattr(self.controller, 'load_class_templates'):
            self.controller.load_class_templates()

    # ---------------------------
    # Error handlers (specific text for this dialog)
    # ---------------------------
    def _on_plans_error(self, error: str) -> None:
        show_error(self, error or "No se pudieron cargar los planes",
                   title=NewSubscriptionUIText.ERROR_TITLE)

    def _on_class_templates_error(self, error: str) -> None:
        show_error(self, error or "No se pudieron cargar las clases",
                   title=NewSubscriptionUIText.ERROR_TITLE)

    # ---------------------------
    # Accept -> sale line
    # ---------------------------
    def _on_accept(self) -> None:
        """Validate and keep the ``membership_new`` line; charging happens in "Cobrar"."""
        if not self._validate_daily_selection():
            return
        line = self._collect_line()
        if not line:
            return

        # Validate seat availability if selected
        selection = self.class_combo.currentData()
        sel_seat = self.seat_combo.currentData()
        if isinstance(sel_seat, Seat):
            start_d = self._selected_start_date()
            ok, message = self.controller.ensure_seat_available(selection, start_d, sel_seat.id)
            if not ok:
                show_warning(self, message or "Lugar no disponible.",
                             title=NewSubscriptionUIText.ERROR_TITLE)
                self.controller.refresh_seats_for_selection(selection, start_d)
                return

        self._line = line
        self.accept()

    def get_line(self) -> Dict[str, Any]:
        """The validated ``membership_new`` sale line (empty until the dialog is accepted)."""
        return dict(self._line or {})

    def _collect_line(self) -> Dict[str, Any]:
        """Build the POS line (snake_case, mapped to GraphQL by PosService)."""
        name = self.name_input.text().strip()
        plan = self.plan_combo.currentData()

        if not isinstance(plan, MembershipPlan):
            show_warning(self, "Selecciona un plan válido.",
                         title=NewSubscriptionUIText.ERROR_TITLE)
            return {}
        if len(name) < 2:
            show_warning(self, "Escribe el nombre completo del socio.",
                         title=NewSubscriptionUIText.ERROR_TITLE)
            return {}
        amount = float(self.amount_input.value())
        if amount <= 0:
            show_warning(self, "El monto debe ser mayor a 0.",
                         title=NewSubscriptionUIText.ERROR_TITLE)
            return {}

        start_d = self._selected_start_date()
        line: Dict[str, Any] = {
            "line_type": "membership_new",
            "full_name": name,
            "email": self.email_input.text().strip() or None,
            "phone_number": self.whatsapp_input.text().strip() or None,  # WhatsApp
            "plan_id": int(plan.id),
            "unit_price": amount,
            "start_at": self._build_start_at(start_d),
            "description": f"Alta: {plan.name}",
        }
        # Same class/seat/day-pass resolution as before: template_id (for the real
        # date) + seat_id, or session_id for a day pass.
        self._append_template_and_seat(line, start_d)
        return line

    # ---------------------------
    # Life cycle
    # ---------------------------
    def closeEvent(self, event) -> None:
        self.controller.cleanup()
        super().closeEvent(event)
