import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import * as problemSourcesApi from "@/api/problemSources";
import type { ProblemSourceScope } from "@/types";
import { cacheStartedJob } from "./tasks";
import { personalKnowledgeKeys, problemSourceKeys, taskKeys } from "./keys";

export function useProblemSourceLibrary(
  taskId: string | undefined,
  scope: ProblemSourceScope,
  query: string,
  enabled: boolean,
) {
  return useQuery({
    queryKey: problemSourceKeys.library(taskId ?? "", scope, query),
    queryFn: () => problemSourcesApi.listProblemSourceLibrary(taskId as string, { scope, query }),
    enabled: Boolean(taskId) && enabled,
  });
}

export function useQuestionPreparationCapabilities(taskId?: string) {
  return useQuery({
    queryKey: problemSourceKeys.capabilities(taskId ?? ""),
    queryFn: () => problemSourcesApi.getQuestionPreparationCapabilities(taskId as string),
    enabled: Boolean(taskId),
    staleTime: 5 * 60 * 1000,
  });
}

export function useProblemSourcePreflight() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: problemSourcesApi.preflightProblemSource,
    onSettled: (_data, _error, variables) => {
      if (variables?.saveToLibrary) {
        queryClient.invalidateQueries({ queryKey: personalKnowledgeKeys.usage() });
      }
    },
  });
}

export function useStartProblemExtraction() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: problemSourcesApi.startProblemExtraction,
    onSuccess: (_data, variables) => {
      return Promise.all([
        queryClient.invalidateQueries({ queryKey: taskKeys.all }),
        queryClient.invalidateQueries({ queryKey: taskKeys.detail(variables.taskId) }),
        queryClient.invalidateQueries({ queryKey: taskKeys.state(variables.taskId) }),
      ]);
    },
  });
}

export function useStartQuestionPreparation() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: problemSourcesApi.startQuestionPreparation,
    onSuccess: (data, variables) => {
      cacheStartedJob(queryClient, variables.taskId, data, "extracting_problems");
      return Promise.all([
        queryClient.invalidateQueries({ queryKey: taskKeys.all }),
        queryClient.invalidateQueries({ queryKey: taskKeys.detail(variables.taskId) }),
        queryClient.invalidateQueries({ queryKey: taskKeys.state(variables.taskId) }),
      ]);
    },
  });
}
