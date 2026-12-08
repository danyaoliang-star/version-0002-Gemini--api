"""Record or withdraw a passage-level clinical review in the configured database."""

import argparse
from pathlib import Path

from backend.clinical_evidence import ClinicalEvidenceReview, ClinicalReviewInput, register


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('record').add_argument('review', type=Path)
    actions.add_parser('withdraw').add_argument('id', type=int)
    args = parser.parse_args()

    from backend.main import Session, engine
    with Session(engine) as db, db.begin():
        if args.action == 'record':
            try:
                review = register(db, ClinicalReviewInput.model_validate_json(args.review.read_bytes()))
            except ValueError as exc:
                parser.error(str(exc))
        else:
            review = db.get(ClinicalEvidenceReview, args.id)
            if review is None:
                parser.error('找不到临床审核记录。')
            review.active = False
        print(f'clinical_review_id={review.id}')


if __name__ == '__main__':
    main()
