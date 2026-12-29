import { SubmissionReviewOverviewPage, StudentAnswerReviewPage, ReviewOverviewPage, ReviewDetailPage } from "@/routes/tasks/reviewPages";
import { useCollection } from "./CollectionContext";

export function LiveReview() {
  const view = useCollection()!;
  const detail = view.row && view.ready(view.row.id);
  if (view.step === "answers") return detail ? <StudentAnswerReviewPage key={view.row?.id} /> : <SubmissionReviewOverviewPage />;
  return detail ? <ReviewDetailPage key={view.row?.id} /> : <ReviewOverviewPage />;
}
