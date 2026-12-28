"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { useAppDialog } from "../../components/AppDialog";
import {
  ProjectCreationDialog,
  type ProjectCreationValues,
} from "../../components/ProjectCreationDialog";
import { AUTH_DISABLED, apiFetch } from "../../lib/api";
import { useNetworkStatus } from "../../lib/network-status";

interface UserResponse {
  id: string;
  email: string;
  display_name: string | null;
  avatar_url: string | null;
  is_admin: boolean;
}

interface ProjectResponse {
  id: string;
  title: string;
  status: string;
  is_demo: boolean;
  created_at: string | null;
  settings: Record<string, unknown>;
}

interface UploadResponse {
  asset_id: string;
  upload_url: string;
  headers: Record<string, string>;
}

function audioContentType(file: File): string {
  const extension = file.name.split(".").at(-1)?.toLowerCase();
  const knownTypes: Record<string, string> = {
    mp3: "audio/mpeg",
    wav: "audio/wav",
    flac: "audio/flac",
  };
  return (extension && knownTypes[extension]) || file.type;
}

function ProjectActions({
  project,
  onRename,
  onDelete,
}: {
  project: ProjectResponse;
  onRename: () => void;
  onDelete: () => void;
}) {
  return (
    <div className="project-actions" role="group" aria-label={`Actions for ${project.title}`}>
      <button
        type="button"
        className="project-action-rename"
        aria-label={`Rename ${project.title}`}
        title="Rename"
        onClick={onRename}
      >
        <svg viewBox="0 0 24 24" aria-hidden="true">
          <path d="M4 20h4l11-11-4-4L4 16v4Z" />
          <path d="m13.5 6.5 4 4" />
        </svg>
      </button>
      <button
        type="button"
        className="project-action-delete"
        aria-label={`Delete ${project.title}`}
        title="Delete"
        onClick={onDelete}
      >
        <svg viewBox="0 0 24 24" aria-hidden="true">
          <path d="M4 7h16" />
          <path d="M9 7V4h6v3" />
          <path d="m6 7 1 13h10l1-13" />
          <path d="M10 11v5M14 11v5" />
        </svg>
      </button>
    </div>
  );
}

export default function ProjectsPage() {
  const router = useRouter();
  const [user, setUser] = useState<UserResponse | null>(null);
  const [projects, setProjects] = useState<ProjectResponse[]>([]);
  const [creationOpen, setCreationOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [creationStatus, setCreationStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const { askConfirmation, requestText, dialog } = useAppDialog();
  const { online, reconnected } = useNetworkStatus();

  const load = useCallback(async () => {
    setProjects(await apiFetch<ProjectResponse[]>("/v1/projects", {}, true));
  }, []);

  async function renameProject(p: ProjectResponse) {
    const next = await requestText({
      title: "RENAME PROJECT",
      message: "The audio and generated tracks will remain linked to this project.",
      inputLabel: "NEW NAME",
      initialValue: p.title,
      confirmLabel: "Save",
    });
    if (!next || next === p.title) return;
    setError(null);
    try {
      await apiFetch(
        `/v1/projects/${p.id}`,
        { method: "PATCH", body: JSON.stringify({ title: next }) },
        true,
      );
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not rename the project");
    }
  }

  async function deleteProject(p: ProjectResponse) {
    const confirmed = await askConfirmation({
      title: "DELETE PROJECT",
      message: `“${p.title}”, its audio, and all generated tracks will be deleted.`,
      confirmLabel: "Delete project",
      tone: "danger",
    });
    if (!confirmed) return;
    setError(null);
    try {
      await apiFetch(`/v1/projects/${p.id}`, { method: "DELETE" }, true);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not delete the project");
    }
  }

  useEffect(() => {
    if (AUTH_DISABLED) {
      setUser({
        id: "local-test",
        email: "",
        display_name: null,
        avatar_url: null,
        is_admin: false,
      });
      load().catch((err) => {
        setError(err instanceof Error ? err.message : "Could not load projects");
      });
      return;
    }
    apiFetch<UserResponse>("/v1/auth/me", {}, true)
      .then((u) => {
        setUser(u);
        return load();
      })
      .catch(() => {
        router.replace("/login");
      });
  }, [router, load]);

  async function handleCreate({
    title,
    audioFile,
    rightsConfirmed,
    analyticsConsent,
  }: ProjectCreationValues) {
    setError(null);
    setCreating(true);
    setCreationStatus("Creating the project…");
    let createdProjectId: string | null = null;
    try {
      const project = await apiFetch<ProjectResponse>(
        "/v1/projects",
        {
          method: "POST",
          body: JSON.stringify({
            title,
            rights_confirmed: rightsConfirmed,
            analytics_consent: analyticsConsent,
          }),
        },
        true,
      );
      createdProjectId = project.id;

      setCreationStatus("Preparing the audio upload…");
      const contentType = audioContentType(audioFile);
      const upload = await apiFetch<UploadResponse>(
        `/v1/projects/${project.id}/uploads`,
        {
          method: "POST",
          body: JSON.stringify({
            filename: audioFile.name,
            content_type: contentType,
            size_bytes: audioFile.size,
          }),
        },
        true,
      );
      setCreationStatus("Uploading audio…");
      const put = await fetch(upload.upload_url, {
        method: "PUT",
        headers: upload.headers,
        body: audioFile,
      });
      if (!put.ok) throw new Error(`The audio upload failed (${put.status})`);
      setCreationStatus("Finalizing the project…");
      await apiFetch(
        `/v1/projects/${project.id}/uploads/${upload.asset_id}/complete`,
        { method: "POST" },
        true,
      );
      router.push(`/projects/${project.id}?view=prepare&want=1`);
      return true;
    } catch (err) {
      if (createdProjectId) {
        try {
          await apiFetch(`/v1/projects/${createdProjectId}`, { method: "DELETE" }, true);
        } catch {
          // El proyecto incompleto queda oculto en cuanto la API pueda completar el borrado.
        }
      }
      setError(
        err instanceof Error
          ? `Could not create the project with its audio: ${err.message}`
          : "Could not create the project with its audio.",
      );
      return false;
    } finally {
      setCreating(false);
      setCreationStatus(null);
    }
  }

  async function handleLogout() {
    try {
      await apiFetch("/v1/auth/logout", { method: "POST" }, true);
    } finally {
      router.replace("/login");
    }
  }

  if (!user) return <p>Loading…</p>;

  return (
    <div className="projects-page">
      <header className="projects-page-header">
        <div>
          <span>LIBRARY</span>
          <h1>Projects</h1>
          <p>One fixed audio source per project. Separate tracks or create transcriptions whenever you need.</p>
        </div>
        <div className="projects-page-session">
        {!AUTH_DISABLED && (
          <div>
            <span>{user.display_name || user.email}</span>
            {user.is_admin && (
              <Link href="/admin/analytics" className="projects-admin-link">
                Analytics
              </Link>
            )}
            <button type="button" className="secondary" onClick={handleLogout}>
              Sign out
            </button>
          </div>
        )}
          <button type="button" className="projects-new-button" onClick={() => { setError(null); setCreationOpen(true); }}>
            <i aria-hidden="true">＋</i> New project
          </button>
        </div>
      </header>

      {(!online || reconnected) && (
        <p className={`network-status ${online ? "is-online" : "is-offline"}`} role="status" aria-live="polite">
          <i aria-hidden="true" />
          {online ? "Connection restored." : "Offline. The form will be kept and retried when the connection returns."}
        </p>
      )}

      {error && !creationOpen && <p className="projects-page-error" role="alert">{error}</p>}

      <section className="projects-library" aria-labelledby="projects-library-title">
        <header>
          <h2 id="projects-library-title">Your projects</h2>
          <span>{projects.length} {projects.length === 1 ? "project" : "projects"}</span>
        </header>
      {projects.length === 0 ? (
        <div className="empty-state projects-empty-state">
          <i aria-hidden="true">♫</i>
          <strong>No projects yet</strong>
          <span>Select an audio file to get started.</span>
          <button type="button" onClick={() => setCreationOpen(true)}>New project</button>
        </div>
      ) : (
        <ul className="project-list">
          {projects.map((p) => (
            <li key={p.id} className="project-list-item">
              <Link href={`/projects/${p.id}`} className="project-list-link" aria-label={`Open ${p.title}`}>
                <i className="project-list-icon" aria-hidden="true">♫</i>
                <span className="project-list-summary">
                  <strong>{p.title}</strong>
                  <span>
                    <em className="project-type-badge">{p.is_demo ? "DEMO" : "AUDIO"}</em>
                    <time dateTime={p.created_at ?? undefined}>
                      {p.created_at ? new Date(p.created_at).toLocaleString() : ""}
                    </time>
                  </span>
                </span>
                <i className="project-list-chevron" aria-hidden="true">›</i>
              </Link>
              <ProjectActions
                project={p}
                onRename={() => renameProject(p)}
                onDelete={() => deleteProject(p)}
              />
            </li>
          ))}
        </ul>
      )}
      </section>
      <ProjectCreationDialog
          open={creationOpen}
          creating={creating}
          error={error}
          status={creationStatus}
          onClose={() => { if (!creating) { setCreationOpen(false); setError(null); } }}
          onCreate={handleCreate}
        />
      {dialog}
    </div>
  );
}
