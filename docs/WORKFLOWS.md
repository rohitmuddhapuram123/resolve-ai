# Workflows
## Payment mismatch
Captured payment with no order after grace period -> event -> Atlas delegates to Nexus -> verify current payment and order -> check reconciliation eligibility -> authorized simulated reconciliation or refund -> Sentinel monitors settlement -> reminder on overdue -> verified settlement -> Atlas closes -> retain experience.
## Delayed delivery
Overdue shipment -> Atlas -> Nexus checks courier status and creates simulated logistics ticket -> Sentinel schedules follow-up -> reminder/escalation -> delivery evidence -> Atlas closes -> retain.
## State machine
detected -> investigating -> action_executed -> awaiting_verification -> resolved. Exceptions: escalated, failed, awaiting_approval. No resolved transition without evidence. Scheduler runs every 10 seconds; demo deadlines 30–60 seconds. Cap reminders at 3 then escalate. Use unique event/action keys and atomic state transitions. Simulation updates settlement/delivery independently of agent claims.
