""" "Step N" is the Nth email of the sequence, as on the Sequence page: the waits
between the emails are rows of sequence_steps too, but not steps to the user."""

# For a sequence_steps row aliased `st` that is an email.
EMAIL_STEP_NUMBER = """(
    SELECT COUNT(*) FROM public.sequence_steps prior
    WHERE prior.workspace_id = st.workspace_id AND prior.sequence_id = st.sequence_id
      AND prior.kind = 'EMAIL' AND prior.position <= st.position)"""
