import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { NewTaskStepper } from "./NewTaskStepper";
import userEvent from "@testing-library/user-event";

vi.mock("@/api/hooks/tasks", () => ({
  useTask: vi.fn(),
}));

vi.mock("@/i18n/I18nProvider", () => ({
  useI18n: () => ({ locale: "en-US", t: (key: string) => key }),
}));

const { useTask } = await import("@/api/hooks/tasks");

function renderStepper(props: React.ComponentProps<typeof NewTaskStepper>) {
  return render(
    <MemoryRouter initialEntries={["/tasks/task-1/review"]}>
      <Routes>
        <Route path="/tasks/:taskId/review" element={<NewTaskStepper {...props} />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("NewTaskStepper workflow guidance", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    (useTask as unknown as ReturnType<typeof vi.fn>).mockReturnValue({
      data: { task_id: "task-1", status: "graded" },
    });
  });

  it("opens read-only Results Analysis after grading even before teacher confirmation", () => {
    const onLockedStepActivate = vi.fn();

    renderStepper({
      currentStep: 6,
      lockedStep: 7,
      lockedStepReason: "One response still needs confirmation.",
      onLockedStepActivate,
    });

    expect(screen.getByRole("link", { name: "newTaskStepComplete" })).toHaveAttribute(
      "href",
      "/tasks/task-1/results",
    );
    expect(onLockedStepActivate).not.toHaveBeenCalled();
  });

  it("blocks previously reachable later stages when the current review has a hard issue", async () => {
    const onLockedStepActivate = vi.fn();
    renderStepper({ currentStep: 2, blockedFromStep: 3, lockedStepReason: "Correct the missing question", onLockedStepActivate });
    expect(screen.queryByRole("link", { name: "newTaskStepSubmissions" })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "newTaskStepComplete" })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "newTaskStepComplete" }));
    expect(onLockedStepActivate).toHaveBeenCalledOnce();
    expect(screen.getByRole("link", { name: "newTaskStepQuestionReview" })).toHaveAttribute("href", "/tasks/task-1/questions");
  });

  it("keeps each connector in normal flow after its step label", () => {
    renderStepper({ currentStep: 1, reachableStep: 1 });

    const uploadLabel = screen.getByText("newTaskStepUpload");
    const step = uploadLabel.closest("li");
    const connector = step?.querySelector<HTMLElement>("[data-step-connector]");

    expect(connector).toBeInTheDocument();
    expect(connector).not.toHaveClass("absolute");
    expect(connector).toHaveClass("mx-1.5", "min-w-2", "flex-1");
    expect(connector?.previousElementSibling).toContainElement(uploadLabel);
  });

  it("uses concise English labels below the wide-screen breakpoint while preserving full accessible names", () => {
    renderStepper({ currentStep: 1, reachableStep: 1 });

    expect(screen.getByText("Questions")).toHaveClass("xl:hidden");
    expect(screen.getByText("newTaskStepUpload")).toHaveClass("hidden", "xl:inline");
    expect(screen.getByRole("link", { name: "newTaskStepUpload" })).toHaveAttribute(
      "title",
      "newTaskStepUpload",
    );
    expect(screen.getByText("Analysis")).toHaveClass("xl:hidden");
  });

  it("returns completed tasks to editable grading setup from the Grading step", () => {
    renderStepper({ currentStep: 6 });

    expect(screen.getByRole("link", { name: "newTaskStepGrading" })).toHaveAttribute(
      "href",
      "/tasks/task-1/grading-setup",
    );
  });

  it("greys stale later steps after the server rewinds to question review", () => {
    (useTask as unknown as ReturnType<typeof vi.fn>).mockReturnValue({
      data: {
        task_id: "task-1",
        status: "problems_ready",
        grading_setup_configured: false,
        problem_data: {
          q1: { q_id: "q1", review_status: "needs_review" },
        },
      },
    });

    renderStepper({ currentStep: 6 });

    expect(screen.getByRole("link", { name: "newTaskStepSubmissions" })).toHaveAttribute("href", "/tasks/task-1/submissions/upload");
    expect(screen.queryByRole("link", { name: "newTaskStepGrading" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "newTaskStepGrading" })).toHaveAttribute("title", "Complete newTaskStepSubmissions first");
  });
  it("explains a future step and links to the prerequisite instead of silently ignoring it", async () => {
    (useTask as unknown as ReturnType<typeof vi.fn>).mockReturnValue({ data: { task_id: "task-1", status: "extracting_problems" } });
    renderStepper({ currentStep: 1 });
    const button = screen.getByRole("button", { name: "newTaskStepReview" });
    button.focus();
    await userEvent.keyboard("{Enter}");
    expect(screen.getByRole("status")).toHaveTextContent("Complete newTaskStepUpload before continuing to newTaskStepReview.");
    expect(screen.getByRole("link", { name: "Go to current step" })).toHaveAttribute("href", "/tasks/task-1/upload/problems");
  });
});

describe("Student submissions", () => {
  it("keeps the code locked until grading settings are confirmed", async () => {
    vi.mocked(useTask).mockReturnValue({ data: { status: "problems_ready" } } as ReturnType<typeof useTask>);
    renderStepper({ currentStep: 5, collecting: true });
    expect(screen.getByRole("link", { name: "Grading Settings" })).toHaveAttribute("aria-current", "step");
    expect(screen.getByRole("link", { name: "Submission Settings" })).toHaveAttribute("href", "/tasks/task-1/submissions/upload?mode=student");
    await userEvent.click(screen.getByRole("button", { name: "Share Code" }));
    expect(screen.getByRole("status")).toHaveTextContent("Complete Grading Settings before continuing to Share Code.");
    expect(screen.queryByRole("link", { name: "Share Code" })).toBeNull();
  });

  it("places the published code between grading settings and submitted answers", () => {
    vi.mocked(useTask).mockReturnValue({ data: { collection: { code: "TEST" } } } as ReturnType<typeof useTask>);
    renderStepper({ currentStep: "code" });
    const links = screen.getAllByRole("link");
    expect(links.slice(3, 7).map(link => link.getAttribute("href"))).toEqual([
      "/tasks/task-1/submissions/upload?mode=student", "/tasks/task-1/grading-setup",
      "/tasks/task-1/submission-code", "/tasks/task-1/submissions",
    ]);
    expect(links[5]).toHaveAttribute("aria-current", "step");
    expect(links[5]).toHaveAccessibleName("Share Code");
  });
});
