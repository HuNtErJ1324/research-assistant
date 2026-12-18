import { Component, lazy, Suspense, useCallback, useMemo, type ReactNode } from "react";
import { Route, Routes, useLocation, useNavigate, type Location } from "react-router-dom";
import { Layout } from "./components/Layout";
import { Drawer, PaperNavContext, paperPath, type PaperNav } from "./components/PaperNav";
import { EmptyState, SkeletonCards } from "./components/ui";
import { DiscoverPage } from "./pages/Discover";
import { ImportPage } from "./pages/Import";
import { InterestsPage } from "./pages/Interests";
import { LibraryPage } from "./pages/Library";
import { PaperPage, PaperView, usePaperIdParam } from "./pages/Paper";
import { ProjectPage } from "./pages/project/ProjectPage";
import { ProjectsPage } from "./pages/Projects";
import { TodayPage } from "./pages/Today";

// Search, notes and settings load on first visit (their own chunks), like the markdown renderer.
const SettingsPage = lazy(() => import("./pages/Settings").then((m) => ({ default: m.SettingsPage })));
const SearchPage = lazy(() => import("./pages/Search").then((m) => ({ default: m.SearchPage })));
const NotesPage = lazy(() => import("./pages/notes/NotesPage").then((m) => ({ default: m.NotesPage })));
const NotePage = lazy(() => import("./pages/notes/NotePage").then((m) => ({ default: m.NotePage })));

/** A lazy page whose chunk can't load (usually: the app was updated since this tab opened). */
class ChunkBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <EmptyState icon="alert" title="Couldn't load this page">
        <p>If the app was updated since this tab was opened, reloading gets the new version.</p>
        <button type="button" className="btn btn-primary" onClick={() => window.location.reload()}>
          Reload
        </button>
      </EmptyState>
    );
  }
}

const PAGE_LOADING = (
  <div className="page page-narrow" aria-busy="true">
    <div className="skeleton-line skeleton-title" />
    <SkeletonCards count={3} />
  </div>
);

function Lazy({ children }: { children: ReactNode }) {
  // Keyed by page: React would otherwise keep one boundary (and its error) across lazy routes.
  const { pathname } = useLocation();
  return (
    <ChunkBoundary key={pathname}>
      <Suspense fallback={PAGE_LOADING}>{children}</Suspense>
    </ChunkBoundary>
  );
}

interface NavState {
  backgroundLocation?: Location;
}

function DrawerPaper({ onClose }: { onClose: () => void }) {
  const id = usePaperIdParam();
  return (
    <Drawer onClose={onClose} label="Paper details">
      <PaperView id={id} inDrawer />
    </Drawer>
  );
}

export function App() {
  const location = useLocation();
  const navigate = useNavigate();
  const background = (location.state as NavState | null)?.backgroundLocation;

  const openPaper = useCallback(
    (id: string, page?: number | null) =>
      navigate(paperPath(id, page), { state: { backgroundLocation: background ?? location } }),
    [navigate, background, location],
  );

  const closePaper = useCallback(() => {
    const idx = (window.history.state as { idx?: number } | null)?.idx ?? 0;
    if (idx > 0) navigate(-1);
    else if (background) navigate(background, { replace: true });
    else navigate("/library");
  }, [navigate, background]);

  const nav = useMemo<PaperNav>(
    () => ({ openPaper, closePaper, drawerOpen: !!background }),
    [openPaper, closePaper, background],
  );

  const mainLocation = background ?? location;

  return (
    <PaperNavContext.Provider value={nav}>
      <Layout path={mainLocation.pathname} inert={!!background}>
        <Routes location={mainLocation}>
          <Route path="/" element={<TodayPage />} />
          <Route path="/brief/:date" element={<TodayPage />} />
          <Route path="/library" element={<LibraryPage />} />
          <Route path="/paper/*" element={<PaperPage />} />
          <Route path="/projects" element={<ProjectsPage />} />
          <Route path="/projects/:id" element={<ProjectPage />} />
          <Route path="/search" element={<Lazy><SearchPage /></Lazy>} />
          <Route path="/notes" element={<Lazy><NotesPage /></Lazy>} />
          <Route path="/notes/:id" element={<Lazy><NotePage /></Lazy>} />
          <Route path="/discover" element={<DiscoverPage />} />
          <Route path="/import" element={<ImportPage />} />
          <Route path="/interests" element={<InterestsPage />} />
          <Route path="/settings" element={<Lazy><SettingsPage /></Lazy>} />
          <Route
            path="*"
            element={
              <EmptyState icon="alert" title="Page not found">
                <p>That address doesn't match anything here.</p>
              </EmptyState>
            }
          />
        </Routes>
      </Layout>
      {background && (
        <Routes>
          <Route path="/paper/*" element={<DrawerPaper onClose={closePaper} />} />
        </Routes>
      )}
    </PaperNavContext.Provider>
  );
}
