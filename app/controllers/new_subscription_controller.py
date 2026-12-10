"""Controller for handling new subscription business logic (refactor: asiento por fecha real según weekday)."""

from datetime import date, datetime, time
from typing import Any, Dict, Optional

from PySide6.QtCore import QDate, QObject, Slot

from ..core.logging import get_logger
from ..threads.authenticated_operations import AuthenticatedOperation
from .base_subscription_controller import BaseSubscriptionController

logger = get_logger(__name__)

class NewSubscriptionController(BaseSubscriptionController):
    """
    Alimenta NewSubscriptionDialog (alta de socio):
    - Carga planes y plantillas de clase
    - Calcula la primera ocurrencia (fecha real) en base a start_date + weekday del template
    - Consulta lugares disponibles para esa fecha real

    Ya no crea la inscripción: el diálogo devuelve una línea ``membership_new`` y
    el POS la cobra con ``createSale`` (persona + suscripción + reservas fijas +
    pago, ligado a la caja abierta), igual que la renovación.
    """

    def __init__(
        self,
        members_service: Any,
        standing_bookings_service: Optional[Any] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(members_service, standing_bookings_service, parent)

        # Operaciones específicas de nuevas suscripciones
        self._current_operation: Optional[AuthenticatedOperation] = None

    # ---------------------------
    # Utilidades (now using base class methods)
    # ---------------------------
    @staticmethod
    def _pydate(qdate: QDate) -> date:
        """Convierte QDate → date (naive)."""
        return date(qdate.year(), qdate.month(), qdate.day())

    @staticmethod
    def _to_utc_datetime(d: date) -> datetime:
        """date → datetime (00:00:00Z)."""
        local_tz = datetime.now().astimezone().tzinfo
        return datetime.combine(d, time.min, tzinfo=local_tz)

    # Note: _next_occurrence_on_or_after and _find_template now available via subscription_service

    # ---------------------------
    # Carga de datos (now inherited from BaseSubscriptionController)
    # ---------------------------
    # Note: load_membership_plans and load_class_templates now inherited from base class

    # ---------------------------
    # Lugares / Asientos (now inherited from BaseSubscriptionController)
    # ---------------------------
    # Note: refresh_seats now inherited from BaseSubscriptionController with improved caching and date calculation

    def _validate_specific_fields(self, form_data: Dict[str, Any]) -> Optional[str]:
        """
        Validate fields specific to new subscription enrollment.

        New subscriptions require full_name since we're creating a new member.
        All other validations (plan_id, amount, payment_method, dates) are
        handled by the shared validate_basic_form_data() in SubscriptionService.
        """
        try:
            # Validate full_name (specific to new subscriptions - creating new member)
            full_name = form_data.get("full_name", "").strip()
            if not full_name:
                return "Nombre completo requerido"

            if len(full_name) < 2:
                return "Nombre debe tener al menos 2 caracteres"

            return None  # Valid
        except Exception as e:
            logger.error(f"Validation error (new subscription specific fields): {e}")
            return "Error de validación"

    def create_subscription_operation(self, form_data: Dict[str, Any]) -> None:
        """The alta is no longer submitted from here.

        NewSubscriptionDialog only builds a ``membership_new`` line; the POS
        checkout charges it with ``createSale`` so the payment lands in the open
        caja and in the corte (``createMemberEnrollment`` bypassed both).
        """
        raise NotImplementedError("El alta se cobra desde «Cobrar» (POS).")

    def cleanup(self) -> None:
        """Cancela operaciones activas (llamar en closeEvent de la vista)."""
        try:
            # Cancel new subscription specific operations
            self._cancel_current_op()

            # Clear group booking state
            self._group_booking_results = None

            # Call parent cleanup for shared resources
            super().cleanup()

            logger.info("NewSubscriptionController cleaned up")
        except Exception as e:
            logger.warning(f"Error during cleanup: {e}")

    def _cancel_current_op(self) -> None:
        """Cancel current operation by disconnecting signals and clearing reference."""
        if self._current_operation:
            try:
                # Desconectar TODAS las señales de esta operación privada local
                # Es seguro usar disconnect() sin parámetros porque:
                # 1. La operación es privada (_current_operation)
                # 2. Solo este controlador conecta slots a estas señales
                # 3. Queremos cancelar TODOS los callbacks pendientes
                self._current_operation.success.disconnect()
                self._current_operation.error.disconnect()
                self._current_operation.finished.disconnect()
            except Exception:
                # Signals might not be connected, ignore errors
                pass
            # Clear the reference to allow garbage collection
            self._current_operation = None

    # ---------------------------
    # Handlers de señales (common ones now inherited from BaseSubscriptionController)
    # ---------------------------
    # Note: Plans, templates, and seats handlers now inherited from base class

    @Slot(str)
    def _on_standing_booking_error(self, error: str) -> None:
        self.standing_booking_error.emit(error or "No se pudo crear la reserva fija")
