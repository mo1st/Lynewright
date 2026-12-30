import { createContext, useContext, useId, type ReactNode } from "react";
import type { ProductionOperation } from "../../../api/productionLinesClient";
import { FormField } from "../../ui/FormControls";
import type { Problem } from "./checks";
import type { Definition, Stage } from "./model";
import { NO_SAMPLES, type ItemShape, type Samples } from "./values";

/** What the forms of one step can see: the line around it, the tools, the last run and its problems. */
export type StageScope = {
  definition: Definition;
  index: number;
  operations: ProductionOperation[];
  /** The list of tools is still on its way, so an empty one says nothing. */
  toolsLoading?: boolean;
  samples: Samples;
  /** Set inside a step that works on the items of a list. */
  item?: ItemShape;
  problems: Problem[];
  /** Start values that were named here but that no step reads yet. */
  extraNames: string[];
  addName: (name: string) => void;
};
const EMPTY: StageScope = { definition: { stages: [] }, index: 0, operations: [], samples: NO_SAMPLES, problems: [], extraNames: [], addName: () => undefined };
const ScopeContext = createContext<StageScope>(EMPTY);
export const StageScopeProvider = ScopeContext.Provider;
export const useStageScope = () => useContext(ScopeContext);
export const useStagesBefore = (): Stage[] => { const { definition, index } = useStageScope(); return definition.stages.slice(0, index); };
export function useProblem(field: string): string | undefined {
  return useStageScope().problems.find((problem) => problem.field === field)?.message;
}

export type ControlProps = { id: string; "aria-describedby"?: string; "aria-invalid"?: true; required?: boolean };
/** A label, its control, a note and an error, tied together for a screen reader. */
export function Field({ label, help, error, required = false, className, children }: {
  label: string; help?: ReactNode; error?: string; required?: boolean; className?: string; children: (control: ControlProps) => ReactNode;
}) {
  const id = useId();
  const described = [help ? `${id}-help` : "", error ? `${id}-error` : ""].filter(Boolean).join(" ") || undefined;
  return <FormField className={className} label={required ? `${label} (required)` : label} htmlFor={id} helpText={help ? <span id={`${id}-help`}>{help}</span> : undefined} error={error ? <span id={`${id}-error`}>{error}</span> : undefined}>
    {children({ id, "aria-describedby": described, "aria-invalid": error ? true : undefined })}
  </FormField>;
}
