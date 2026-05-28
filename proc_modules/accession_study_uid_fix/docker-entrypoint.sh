#!/bin/bash
# docker-entrypoint.sh
echo "Starting accession_study_uid_fix module..."
python /app/accession_study_uid_fix.py "$MERCURE_IN_DIR" "$MERCURE_OUT_DIR"
exit_code=$?
echo "Processing complete with exit code: $exit_code"
exit $exit_code
