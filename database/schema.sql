BEGIN;

CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE TABLE public.customers(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), name text NOT NULL, email text UNIQUE NOT NULL, created_at timestamptz DEFAULT now());
CREATE TABLE public.orders(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), customer_id uuid NOT NULL REFERENCES public.customers(id), product_name text NOT NULL, amount numeric(12,2) NOT NULL CHECK(amount>=0), currency text DEFAULT 'INR', status text NOT NULL DEFAULT 'pending', created_at timestamptz DEFAULT now());
CREATE TABLE public.payments(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), order_id uuid REFERENCES public.orders(id), customer_id uuid NOT NULL REFERENCES public.customers(id), transaction_ref text UNIQUE NOT NULL, checkout_ref text, amount numeric(12,2) NOT NULL CHECK(amount>=0), gateway text, status text NOT NULL DEFAULT 'pending', refund_status text DEFAULT 'none', refund_ref text UNIQUE, created_at timestamptz DEFAULT now());
CREATE TABLE public.shipments(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), order_id uuid NOT NULL REFERENCES public.orders(id), courier text, tracking_number text UNIQUE, status text DEFAULT 'processing', expected_delivery timestamptz, actual_delivery timestamptz, last_update timestamptz DEFAULT now());
CREATE TABLE public.cases(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), customer_id uuid NOT NULL REFERENCES public.customers(id), order_id uuid REFERENCES public.orders(id), payment_id uuid REFERENCES public.payments(id), issue_type text NOT NULL, description text, status text NOT NULL DEFAULT 'detected' CHECK(status IN ('detected','investigating','action_executed','awaiting_verification','resolved','escalated','failed','awaiting_approval')), priority text DEFAULT 'medium', assigned_agent text, band_room_id text, resolution_summary text, resolution_evidence jsonb, memory_enabled boolean DEFAULT true, created_at timestamptz DEFAULT now(), resolved_at timestamptz, CHECK(status <> 'resolved' OR (resolution_evidence IS NOT NULL AND resolved_at IS NOT NULL)));
CREATE UNIQUE INDEX active_order_issue ON public.cases(order_id,issue_type) WHERE order_id IS NOT NULL AND status NOT IN ('resolved','failed');
CREATE UNIQUE INDEX active_payment_issue ON public.cases(payment_id,issue_type) WHERE payment_id IS NOT NULL AND status NOT IN ('resolved','failed');
CREATE TABLE public.commitments(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), case_id uuid NOT NULL REFERENCES public.cases(id), promised_action text NOT NULL, responsible_party text NOT NULL, due_at timestamptz NOT NULL, next_check_at timestamptz NOT NULL, status text DEFAULT 'pending', reminder_count integer DEFAULT 0, lease_until timestamptz, completion_evidence jsonb, completed_at timestamptz);
CREATE TABLE public.agent_logs(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), case_id uuid REFERENCES public.cases(id), agent_name text NOT NULL, event_type text NOT NULL, input_data jsonb, output_data jsonb, decision_summary text, band_message_id text, created_at timestamptz DEFAULT now());
CREATE TABLE public.notifications(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), case_id uuid NOT NULL REFERENCES public.cases(id), recipient text NOT NULL, channel text DEFAULT 'in_app', message text NOT NULL, status text DEFAULT 'pending', idempotency_key text UNIQUE NOT NULL, sent_at timestamptz, created_at timestamptz DEFAULT now());
CREATE TABLE public.business_events(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), event_type text NOT NULL, event_key text UNIQUE NOT NULL, payload jsonb NOT NULL, status text DEFAULT 'pending', lease_until timestamptz, created_at timestamptz DEFAULT now(), processed_at timestamptz);
CREATE TABLE public.agent_actions(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), case_id uuid NOT NULL REFERENCES public.cases(id), agent_name text NOT NULL, action_type text NOT NULL, idempotency_key text UNIQUE NOT NULL, request_data jsonb, result_data jsonb, status text DEFAULT 'pending', created_at timestamptz DEFAULT now());
CREATE TABLE public.memory_records(id uuid PRIMARY KEY DEFAULT gen_random_uuid(), case_id uuid REFERENCES public.cases(id), bank_id text NOT NULL, document_id text, operation text NOT NULL, content_summary text, status text DEFAULT 'pending', created_at timestamptz DEFAULT now());
CREATE INDEX idx_cases_status ON public.cases(status);
CREATE INDEX idx_commitments_due ON public.commitments(status,next_check_at);
CREATE INDEX idx_events_status ON public.business_events(status,created_at);
CREATE INDEX idx_logs_case ON public.agent_logs(case_id,created_at);
CREATE INDEX idx_orders_customer ON public.orders(customer_id);
CREATE INDEX idx_cases_customer_status ON public.cases(customer_id,status);
CREATE INDEX idx_commitments_case ON public.commitments(case_id);
CREATE INDEX idx_shipments_expected_delivery ON public.shipments(expected_delivery);

ALTER TABLE public.customers ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.payments ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.shipments ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.cases ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.commitments ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.notifications ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.business_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_actions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.memory_records ENABLE ROW LEVEL SECURITY;

-- Backend-only access initially. Implement scoped authorization and atomic claim/action functions before exposing endpoints.

COMMIT;
