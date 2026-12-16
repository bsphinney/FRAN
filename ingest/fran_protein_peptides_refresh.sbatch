#!/bin/bash
#SBATCH --job-name=fran_protpep_refresh
#SBATCH --account=genome-center-grp
#SBATCH --partition=high
#SBATCH --qos=genome-center-grp-high-qos
#SBATCH --time=12:00:00
#SBATCH --cpus-per-task=1
#SBATCH --mem=2G
#SBATCH --output=/quobyte/proteomics-grp/de-limp/fran_refresh/logs/protpep_refresh_%j.out
# Rebuild delimp_protein_peptides (the precomputed peptide list behind the protein page). See
# refresh_protein_peptides.py for why it exists and what it costs.
#
# Same account, partition and QOS as fran_mv_refresh.sbatch, for the reasons recorded there: the
# job only issues SQL and waits while PG Farm does the work, and nodes in `high` were verified to
# reach PG Farm:5432. `high` is not preemptible, which matters: a requeue would restart a
# multi-hour build from the top.
#
# ITS OWN JOB, NOT A PAYLOAD OF fran_mv_refresh. That job already runs close to its wall, and a
# job killed at the wall never prints its final rc line.
#
# TIME 12 h is a first guess, not a measurement: nothing of this shape has run yet. The script is
# safe to kill at any point before its last step -- it builds beside the live table and swaps
# names only at the end -- so a timeout costs a rerun, never a broken page.
set -uo pipefail
source /etc/profile.d/modules.sh 2>/dev/null || true
source /etc/profile.d/hpccf.sh   2>/dev/null || true
D=/quobyte/proteomics-grp/de-limp/fran_refresh
export DELIMP_PG_TOKEN_FILE="$D/.pgfarm_token"   # FRAN secret; the token helper exchanges it fresh
echo "===== fran protein-peptides refresh $(date '+%F %T') on $(hostname) ====="
/quobyte/proteomics-grp/brett/stan_venv/bin/python -u \
    /quobyte/proteomics-grp/brett/glendon/fran_ingest/refresh_protein_peptides.py "$@"
rc=$?
echo "===== done protpep_rc=$rc $(date '+%F %T') ====="
exit $rc
