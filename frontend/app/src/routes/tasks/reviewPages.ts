import React from "react";

export const QuestionPreparationOverviewPage = React.lazy(() =>
  import("@/routes/tasks/QuestionPreparationOverviewPage").then((module) => ({ default: module.QuestionPreparationOverviewPage })),
);
export const QuestionPreparationDetailPage = React.lazy(() =>
  import("@/routes/tasks/QuestionPreparationDetailPage").then((module) => ({ default: module.QuestionPreparationDetailPage })),
);
export const SubmissionReviewOverviewPage = React.lazy(() =>
  import("@/routes/tasks/SubmissionReviewOverviewPage").then((module) => ({ default: module.SubmissionReviewOverviewPage })),
);
export const StudentAnswerReviewPage = React.lazy(() =>
  import("@/routes/tasks/StudentAnswerReviewPage").then((module) => ({ default: module.StudentAnswerReviewPage })),
);
export const ReviewOverviewPage = React.lazy(() =>
  import("@/routes/tasks/ReviewOverviewPage").then((module) => ({ default: module.ReviewOverviewPage })),
);
export const ReviewDetailPage = React.lazy(() =>
  import("@/routes/tasks/ReviewDetailPage").then((module) => ({ default: module.ReviewDetailPage })),
);
