import unittest
from unittest.mock import MagicMock, patch

from unit.api.payment_resource import PaymentResource
from unit.models import UnitError
from unit.models.payment import WirePaymentDTO


def _wire_payment_response(status: str) -> dict:
    return {
        "data": {
            "type": "wirePayment",
            "id": "2001",
            "attributes": {
                "createdAt": "2026-12-01T15:00:00.000Z",
                "amount": 5000,
                "direction": "Credit",
                "description": "Wire payment",
                "status": status,
                "tags": {},
            },
            "relationships": {
                "account": {"data": {"type": "depositAccount", "id": "10001"}},
                "customer": {"data": {"type": "businessCustomer", "id": "100"}},
            },
        }
    }


class TestPaymentCancel(unittest.TestCase):
    @patch("unit.api.base_resource.requests.post")
    def test_cancel_forwards_timeout_and_decodes_payment(self, mock_post):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = _wire_payment_response(status="Canceled")
        mock_post.return_value = mock_response

        resource = PaymentResource(api_url="https://api.s.unit.sh", token="token")
        response = resource.cancel(payment_id="2001", timeout=5)

        self.assertEqual(
            mock_post.call_args.args,
            ("https://api.s.unit.sh/payments/2001/cancel",),
        )
        self.assertIsNone(mock_post.call_args.kwargs["data"])
        self.assertEqual(mock_post.call_args.kwargs["timeout"], 5)
        self.assertIsInstance(response.data, WirePaymentDTO)
        self.assertEqual(response.data.id, "2001")
        self.assertEqual(response.data.attributes["status"], "Canceled")

    @patch("unit.api.base_resource.requests.post")
    def test_cancel_defaults_timeout_to_none(self, mock_post):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = _wire_payment_response(status="Canceled")
        mock_post.return_value = mock_response

        resource = PaymentResource(api_url="https://api.s.unit.sh", token="token")
        resource.cancel(payment_id="2001")

        self.assertIsNone(mock_post.call_args.kwargs["timeout"])

    @patch("unit.api.base_resource.requests.post")
    def test_cancel_returns_unit_error_with_timeout(self, mock_post):
        mock_post.return_value.status_code = 400
        mock_post.return_value.json.return_value = {
            "errors": [{"status": "400", "title": "Cannot cancel wire payment"}]
        }

        resource = PaymentResource(api_url="https://api.s.unit.sh", token="token")
        response = resource.cancel(payment_id="2001", timeout=5)

        self.assertEqual(mock_post.call_args.kwargs["timeout"], 5)
        self.assertIsInstance(response, UnitError)
        self.assertEqual(response.errors[0].title, "Cannot cancel wire payment")


if __name__ == "__main__":
    unittest.main()
