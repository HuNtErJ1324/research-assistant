import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import { useStatus } from "../api/queries";
import { Icon, Spinner } from "./Icon";
import { useToast } from "./Toast";

/**
 * While the sample library (backend demo.py) is loaded: say so on every page, point to Settings to connect
 * real accounts, and offer to remove it.
 */
export function SampleBanner() {
  const { data: status } = useStatus();
  const qc = useQueryClient();
  const toast = useToast();
  const clear = useMutation({
    mutationFn: api.clearDemo,
    onSuccess: (r) => {
      qc.invalidateQueries();
      const kept = r.kept ? ` Kept ${r.kept} that your alphaXiv, Zotero or projects also have.` : "";
      toast.success(`Removed the sample library.${kept}`);
    },
    onError: (err) => toast.error(`Couldn't remove the sample library: ${err.message}`),
  });
  if (!status?.demo) return null;

  return (
    <div className="callout sample-banner" role="note">
      <Icon name="info" />
      <div className="callout-body">
        <span>
          <strong>Sample library.</strong> These {status.demo.papers} papers are real arXiv papers; the reading
          history, notes, projects and briefs around them are made up so you can look around.{" "}
          <Link to="/settings#connections">Set up the agent harness, Zotero or GitHub</Link> to bring in your own.
        </span>
        <button
          type="button"
          className="btn btn-sm"
          disabled={clear.isPending}
          onClick={() => {
            if (window.confirm("Remove the sample papers, notes, projects and briefs? Your own data stays.")) clear.mutate();
          }}
        >
          {clear.isPending ? <Spinner /> : <Icon name="trash" />} Remove sample data
        </button>
      </div>
    </div>
  );
}
