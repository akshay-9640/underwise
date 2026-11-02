"""Evaluate a validated facts JSON; has no dependency on an LLM API key."""
import argparse
from pathlib import Path
from .models import SubmissionFacts
from .rules import evaluate


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("facts",type=Path)
    parser.add_argument("--output",type=Path)
    args=parser.parse_args()
    facts=SubmissionFacts.model_validate_json(args.facts.read_text())
    output=evaluate(facts).model_dump_json(indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(output+"\n")
    else: print(output)


if __name__ == "__main__": main()
