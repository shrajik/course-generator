"use client";

import { AdminPageHeader } from "@/components/admin/AdminUI";
import { ArtifactWorkspace } from "@/components/admin/artifacts/ArtifactWorkspace";

/**
 * Fine-grained review for artifact memory (Memory 2) - chapters, visuals, question sets, activities
 * and case studies extracted from approved courses. Approving a course approves everything it offered
 * together; this screen is for reviewing - and testing the reuse of - one artifact at a time.
 */
export default function AdminVisualsPage() {
  return (
    <div className="space-y-5">
      <AdminPageHeader
        eyebrow="Artifact memory"
        title="Visual & content library"
        description="Review and approve reusable visuals, chapters and question sets extracted from approved courses, one at a time. Only an approved, active version is ever offered to a new chapter."
      />
      <ArtifactWorkspace />
    </div>
  );
}
