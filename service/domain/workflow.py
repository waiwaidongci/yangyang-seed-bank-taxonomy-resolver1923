"""Register seed bank taxonomy resolver business actions."""
from . import taxonomy, accessions, loan_terms, name_resolution, loan_referrals


def configure(db):
    taxonomy.configure(db)
    accessions.configure(db)
    loan_terms.configure(db)
    loan_referrals.configure(db)


ACTIONS = {
    "stage-taxonomy": taxonomy.stage,
    "activate-taxonomy": taxonomy.activate,
    "taxonomy-policy": taxonomy.read,
    "taxonomy-timeline": taxonomy.timeline,
    "taxonomy-diff": taxonomy.differing_keys,
    "submit-accession": accessions.ingest,
    "get-accession": accessions.read,
    "accession-revisions": accessions.history,
    "accession-quarantine": accessions.exclusions,
    "declare-loan-terms": loan_terms.publish,
    "loan-terms": loan_terms.read,
    "loan-term-history": loan_terms.history,
    "loan-coverage": loan_terms.inspect,
    "resolve-loan-name": name_resolution.search,
    "explain-accession": name_resolution.explain,
    "compare-taxonomy-days": name_resolution.compare,
    "issue-loan-referral": loan_referrals.issue,
    "loan-referral-status": loan_referrals.status,
    "revoke-loan-referral": loan_referrals.cancel,
    "loan-referral-history": loan_referrals.history,
    "stock-by-origin": loan_terms.loan_stock_by_origin,
    "preview-synonym": name_resolution.synonym_preview,
}
REPLAY_ACTIONS = ('stage-taxonomy', 'activate-taxonomy', 'submit-accession', 'declare-loan-terms')
