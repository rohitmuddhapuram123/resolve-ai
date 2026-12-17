-- Apply after schema.sql on an isolated demo database.
-- Fixture IDs and references are fixed. Relative times use the first insert's
-- transaction timestamp. Reruns preserve existing rows and their deadlines.
BEGIN;

INSERT INTO public.customers (id, name, email, created_at)
VALUES
    ('10000000-0000-4000-8000-000000000001', 'Mira Fenwick', 'mira.fenwick@example.com', CURRENT_TIMESTAMP - INTERVAL '30 days'),
    ('10000000-0000-4000-8000-000000000002', 'Arun Bellmere', 'arun.bellmere@example.com', CURRENT_TIMESTAMP - INTERVAL '30 days'),
    ('10000000-0000-4000-8000-000000000003', 'Leena Valehart', 'leena.valehart@example.com', CURRENT_TIMESTAMP - INTERVAL '30 days'),
    ('10000000-0000-4000-8000-000000000004', 'Dev Ashwick', 'dev.ashwick@example.com', CURRENT_TIMESTAMP - INTERVAL '30 days'),
    ('10000000-0000-4000-8000-000000000005', 'Tara Mossfield', 'tara.mossfield@example.com', CURRENT_TIMESTAMP - INTERVAL '30 days'),
    ('10000000-0000-4000-8000-000000000006', 'Kiran Brookmere', 'kiran.brookmere@example.com', CURRENT_TIMESTAMP - INTERVAL '30 days'),
    ('10000000-0000-4000-8000-000000000007', 'Isha Rowanby', 'isha.rowanby@example.com', CURRENT_TIMESTAMP - INTERVAL '30 days'),
    ('10000000-0000-4000-8000-000000000008', 'Ravi Wrenford', 'ravi.wrenford@example.com', CURRENT_TIMESTAMP - INTERVAL '30 days'),
    ('10000000-0000-4000-8000-000000000009', 'Nila Thorneby', 'nila.thorneby@example.com', CURRENT_TIMESTAMP - INTERVAL '30 days'),
    ('10000000-0000-4000-8000-000000000010', 'Avi Dovewell', 'avi.dovewell@example.com', CURRENT_TIMESTAMP - INTERVAL '30 days')
ON CONFLICT (id) DO NOTHING;

INSERT INTO public.orders (id, customer_id, product_name, amount, currency, status, created_at)
VALUES
    ('20000000-0000-4000-8000-000000000001', '10000000-0000-4000-8000-000000000001', 'Canvas tote', 749.00, 'INR', 'delivered', CURRENT_TIMESTAMP - INTERVAL '8 days'),
    ('20000000-0000-4000-8000-000000000002', '10000000-0000-4000-8000-000000000002', 'Steel water bottle', 1199.00, 'INR', 'shipped', CURRENT_TIMESTAMP - INTERVAL '2 days'),
    ('20000000-0000-4000-8000-000000000003', '10000000-0000-4000-8000-000000000003', 'Reading lamp', 1699.00, 'INR', 'shipped', CURRENT_TIMESTAMP - INTERVAL '6 days'),
    ('20000000-0000-4000-8000-000000000004', '10000000-0000-4000-8000-000000000004', 'Desk organizer', 899.00, 'INR', 'cancelled', CURRENT_TIMESTAMP - INTERVAL '5 days'),
    ('20000000-0000-4000-8000-000000000005', '10000000-0000-4000-8000-000000000005', 'Wool throw', 2199.00, 'INR', 'cancelled', CURRENT_TIMESTAMP - INTERVAL '4 days'),
    ('20000000-0000-4000-8000-000000000008', '10000000-0000-4000-8000-000000000008', 'Ceramic mug', 549.00, 'INR', 'delivered', CURRENT_TIMESTAMP - INTERVAL '7 days'),
    ('20000000-0000-4000-8000-000000000009', '10000000-0000-4000-8000-000000000009', 'Drawing kit', 1349.00, 'INR', 'shipped', CURRENT_TIMESTAMP - INTERVAL '7 days'),
    ('20000000-0000-4000-8000-000000000010', '10000000-0000-4000-8000-000000000010', 'Pocket notebook', 299.00, 'INR', 'pending', CURRENT_TIMESTAMP - INTERVAL '10 minutes')
ON CONFLICT (id) DO NOTHING;

-- Orderless captures 006 and 007 are old enough for a typical demo grace
-- period. Leave them without open cases so detection can create the cases.
INSERT INTO public.payments (
    id, order_id, customer_id, transaction_ref, checkout_ref, amount, gateway, status, refund_status, created_at
)
VALUES
    ('30000000-0000-4000-8000-000000000001', '20000000-0000-4000-8000-000000000001', '10000000-0000-4000-8000-000000000001', 'demo-seed-txn-001', 'demo-seed-checkout-001', 749.00, 'simulated', 'captured', 'none', CURRENT_TIMESTAMP - INTERVAL '8 days'),
    ('30000000-0000-4000-8000-000000000002', '20000000-0000-4000-8000-000000000002', '10000000-0000-4000-8000-000000000002', 'demo-seed-txn-002', 'demo-seed-checkout-002', 1199.00, 'simulated', 'captured', 'none', CURRENT_TIMESTAMP - INTERVAL '2 days'),
    ('30000000-0000-4000-8000-000000000003', '20000000-0000-4000-8000-000000000003', '10000000-0000-4000-8000-000000000003', 'demo-seed-txn-003', 'demo-seed-checkout-003', 1699.00, 'simulated', 'captured', 'none', CURRENT_TIMESTAMP - INTERVAL '6 days'),
    ('30000000-0000-4000-8000-000000000004', '20000000-0000-4000-8000-000000000004', '10000000-0000-4000-8000-000000000004', 'demo-seed-txn-004', 'demo-seed-checkout-004', 899.00, 'simulated', 'captured', 'pending', CURRENT_TIMESTAMP - INTERVAL '5 days'),
    ('30000000-0000-4000-8000-000000000005', '20000000-0000-4000-8000-000000000005', '10000000-0000-4000-8000-000000000005', 'demo-seed-txn-005', 'demo-seed-checkout-005', 2199.00, 'simulated', 'captured', 'pending', CURRENT_TIMESTAMP - INTERVAL '4 days'),
    ('30000000-0000-4000-8000-000000000006', NULL, '10000000-0000-4000-8000-000000000006', 'demo-seed-txn-006', 'demo-seed-checkout-006', 1299.00, 'simulated', 'captured', 'none', CURRENT_TIMESTAMP - INTERVAL '2 hours'),
    ('30000000-0000-4000-8000-000000000007', NULL, '10000000-0000-4000-8000-000000000007', 'demo-seed-txn-007', 'demo-seed-checkout-007', 1899.00, 'simulated', 'captured', 'none', CURRENT_TIMESTAMP - INTERVAL '90 minutes'),
    ('30000000-0000-4000-8000-000000000008', '20000000-0000-4000-8000-000000000008', '10000000-0000-4000-8000-000000000008', 'demo-seed-txn-008', 'demo-seed-checkout-008', 549.00, 'simulated', 'captured', 'none', CURRENT_TIMESTAMP - INTERVAL '7 days'),
    ('30000000-0000-4000-8000-000000000009', '20000000-0000-4000-8000-000000000009', '10000000-0000-4000-8000-000000000009', 'demo-seed-txn-009', 'demo-seed-checkout-009', 1349.00, 'simulated', 'captured', 'none', CURRENT_TIMESTAMP - INTERVAL '7 days'),
    ('30000000-0000-4000-8000-000000000010', '20000000-0000-4000-8000-000000000010', '10000000-0000-4000-8000-000000000010', 'demo-seed-txn-010', 'demo-seed-checkout-010', 299.00, 'simulated', 'pending', 'none', CURRENT_TIMESTAMP - INTERVAL '10 minutes')
ON CONFLICT (id) DO NOTHING;

-- Shipment 003 has a ledger case. Shipment 009 is left for overdue detection.
INSERT INTO public.shipments (
    id, order_id, courier, tracking_number, status, expected_delivery, actual_delivery, last_update
)
VALUES
    ('40000000-0000-4000-8000-000000000001', '20000000-0000-4000-8000-000000000001', 'Demo Parcel Service', 'demo-seed-track-001', 'delivered', CURRENT_TIMESTAMP - INTERVAL '3 days', CURRENT_TIMESTAMP - INTERVAL '4 days', CURRENT_TIMESTAMP - INTERVAL '4 days'),
    ('40000000-0000-4000-8000-000000000002', '20000000-0000-4000-8000-000000000002', 'Demo Parcel Service', 'demo-seed-track-002', 'in_transit', CURRENT_TIMESTAMP + INTERVAL '2 days', NULL, CURRENT_TIMESTAMP - INTERVAL '3 hours'),
    ('40000000-0000-4000-8000-000000000003', '20000000-0000-4000-8000-000000000003', 'Demo Parcel Service', 'demo-seed-track-003', 'in_transit', CURRENT_TIMESTAMP - INTERVAL '1 day', NULL, CURRENT_TIMESTAMP - INTERVAL '2 days'),
    ('40000000-0000-4000-8000-000000000008', '20000000-0000-4000-8000-000000000008', 'Demo Parcel Service', 'demo-seed-track-008', 'delivered', CURRENT_TIMESTAMP - INTERVAL '2 days', CURRENT_TIMESTAMP - INTERVAL '3 days', CURRENT_TIMESTAMP - INTERVAL '3 days'),
    ('40000000-0000-4000-8000-000000000009', '20000000-0000-4000-8000-000000000009', 'Demo Parcel Service', 'demo-seed-track-009', 'in_transit', CURRENT_TIMESTAMP - INTERVAL '2 days', NULL, CURRENT_TIMESTAMP - INTERVAL '3 days')
ON CONFLICT (id) DO NOTHING;

-- Open scenario snapshots for exercising the ledger and scheduler.
INSERT INTO public.cases (
    id, customer_id, order_id, payment_id, issue_type, description, status, created_at
)
VALUES
    ('50000000-0000-4000-8000-000000000003', '10000000-0000-4000-8000-000000000003', '20000000-0000-4000-8000-000000000003', '30000000-0000-4000-8000-000000000003', 'delayed_delivery', 'Demo fixture: shipment is overdue and delivery is unverified.', 'awaiting_verification', CURRENT_TIMESTAMP - INTERVAL '2 hours'),
    ('50000000-0000-4000-8000-000000000004', '10000000-0000-4000-8000-000000000004', '20000000-0000-4000-8000-000000000004', '30000000-0000-4000-8000-000000000004', 'pending_refund', 'Demo fixture: simulated refund is awaiting settlement.', 'awaiting_verification', CURRENT_TIMESTAMP - INTERVAL '3 hours'),
    ('50000000-0000-4000-8000-000000000005', '10000000-0000-4000-8000-000000000005', '20000000-0000-4000-8000-000000000005', '30000000-0000-4000-8000-000000000005', 'pending_refund', 'Demo fixture: repeated request for the same pending simulated refund.', 'awaiting_verification', CURRENT_TIMESTAMP - INTERVAL '4 hours')
ON CONFLICT (id) DO NOTHING;

-- Due in 45 seconds, already overdue, and overdue at the reminder limit.
-- The last counter is synthetic scheduler input, not notification history.
INSERT INTO public.commitments (
    id, case_id, promised_action, responsible_party, due_at, next_check_at, status, reminder_count
)
VALUES
    ('60000000-0000-4000-8000-000000000003', '50000000-0000-4000-8000-000000000003', 'Check the simulated shipment for delivery evidence.', 'Sentinel', CURRENT_TIMESTAMP + INTERVAL '45 seconds', CURRENT_TIMESTAMP + INTERVAL '45 seconds', 'pending', 0),
    ('60000000-0000-4000-8000-000000000004', '50000000-0000-4000-8000-000000000004', 'Check the simulated refund for settlement evidence.', 'Sentinel', CURRENT_TIMESTAMP - INTERVAL '30 seconds', CURRENT_TIMESTAMP - INTERVAL '30 seconds', 'pending', 0),
    ('60000000-0000-4000-8000-000000000005', '50000000-0000-4000-8000-000000000005', 'Check settlement and escalate if evidence is still absent.', 'Sentinel', CURRENT_TIMESTAMP - INTERVAL '4 minutes', CURRENT_TIMESTAMP - INTERVAL '10 seconds', 'pending', 3)
ON CONFLICT (id) DO NOTHING;

-- Submit identical pending fixture requests with one shared idempotency key.
-- A fresh load retains one pending row, with no result or settlement evidence.
INSERT INTO public.agent_actions (
    id, case_id, agent_name, action_type, idempotency_key, request_data, status, created_at
)
VALUES
    ('70000000-0000-4000-8000-000000000005', '50000000-0000-4000-8000-000000000005', 'Nexus', 'simulated_refund', 'demo-seed-refund-payment-005', '{"payment_id":"30000000-0000-4000-8000-000000000005","amount":"2199.00","currency":"INR"}'::jsonb, 'pending', CURRENT_TIMESTAMP - INTERVAL '4 hours'),
    ('70000000-0000-4000-8000-000000000005', '50000000-0000-4000-8000-000000000005', 'Nexus', 'simulated_refund', 'demo-seed-refund-payment-005', '{"payment_id":"30000000-0000-4000-8000-000000000005","amount":"2199.00","currency":"INR"}'::jsonb, 'pending', CURRENT_TIMESTAMP - INTERVAL '4 hours')
ON CONFLICT (idempotency_key) DO NOTHING;

COMMIT;
