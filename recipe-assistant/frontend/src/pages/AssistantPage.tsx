import { useCallback, useEffect, useRef, useState } from "react";
import { Box, Button, IconButton, Typography, useMediaQuery } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import AddIcon from "@mui/icons-material/Add";
import ForumOutlinedIcon from "@mui/icons-material/ForumOutlined";
import { deleteThread, getAssistantStatus, listThreads } from "../api/client";
import Composer from "../components/assistant/Composer";
import StarterQuestions from "../components/assistant/StarterQuestions";
import ThreadDrawer from "../components/assistant/ThreadDrawer";
import TurnView, { Activity, Question } from "../components/assistant/TurnView";
import { useConfirm } from "../components/common/ConfirmProvider";
import ErrorState from "../components/common/ErrorState";
import LoadingState from "../components/common/LoadingState";
import { BOTTOM_NAV_HEIGHT } from "../components/layout/BottomNav";
import PageBody from "../components/layout/PageBody";
import { useNotification } from "../components/NotificationProvider";
import { useRegisterRefresh } from "../components/RefreshProvider";
import { createKeptState } from "../hooks/keptState";
import { noAnswer, withLimit } from "../hooks/sharedData";
import { useAssistantThread } from "../hooks/useAssistantThread";
import { OWN_LIMIT_MS, useRead } from "../hooks/useRead";
import { useStickToEnd } from "../hooks/useStickToEnd";
import type { AssistantStatus, ThreadSummary } from "../types";
import { errorText, isRefusal, ReasonedError } from "../utils/format";

const THREAD_KEY = "assistant-thread";

/** The conversation on screen: kept over a change of page, and over a reload of
 *  the browser tab. `view` counts the times one was picked or begun. */
const opened = createKeptState<{ view: number; id: number | null }>({
  view: 0,
  id: Number(sessionStorage.getItem(THREAD_KEY)) || null,
});
const show = (id: number | null, view = opened.get().view + 1) => {
  if (id === null) sessionStorage.removeItem(THREAD_KEY);
  else sessionStorage.setItem(THREAD_KEY, String(id));
  opened.set(() => ({ view, id }));
};

/** What has been typed and not been sent; it waits for the person to come back. */
const keptDraft = createKeptState("");

/** What the page's frame takes of the height: the bar at the top and the page's
 *  margins, on a phone also the navigation. Only so that the input of a short
 *  conversation is at the bottom; it stays in view in any case. */
const MIN_HEIGHT = {
  xs: `calc(100vh - ${57 + 32 + BOTTOM_NAV_HEIGHT}px - env(safe-area-inset-top, 0px) - env(safe-area-inset-bottom, 0px))`,
  sm: `calc(100vh - ${65 + 32 + BOTTOM_NAV_HEIGHT}px - env(safe-area-inset-top, 0px) - env(safe-area-inset-bottom, 0px))`,
  md: `calc(100vh - ${65 + 48}px)`,
};

type ConversationProps = {
  firstId: number | null;
  view: number;
  status: AssistantStatus | null;
  /** The list of conversations is out of date. */
  onChanged: () => unknown;
  onNew: () => void;
  /** Opens the list; absent where it is on screen anyway. */
  onList?: () => void;
};

const Conversation = ({ firstId, view, status, onChanged, onNew, onList }: ConversationProps) => {
  const { notify } = useNotification();
  const conversation = useAssistantThread(firstId, {
    onCreated: (id) => {
      if (opened.get().view === view) show(id, view); // else another one has been opened meanwhile
    },
    onGone: () => {
      notify("Dieses Gespräch gibt es nicht mehr.", "info");
      onNew();
    },
  });
  const { thread, turns, asked, runningTurn, live, problem, readError, decisions } = conversation;
  const { read, send, apply, dismiss } = conversation;
  const draft = keptDraft.use();
  const answering = asked !== null || runningTurn !== null;
  const available = status?.available === true;
  const canAsk = available && !thread?.closed;
  const empty = turns.length === 0 && asked === null;

  const content = useRef<HTMLDivElement>(null);
  const goToEnd = useStickToEnd(content, !empty);

  useRegisterRefresh(read);

  // The list says which one is being answered, and where a card waits.
  const waitingCards = turns.flatMap(({ cards }) => cards).filter(({ status: now }) => now === "pending").length;
  useEffect(() => void onChanged(), [onChanged, runningTurn, waitingCards]);

  const ask = async (question: string) => {
    const text = question.trim();
    if (!text || answering) return;
    goToEnd();
    const sent = await send(text);
    // Back into the input, unless something new stands there.
    if (!sent) keptDraft.set((now) => now || text);
  };
  const askDraft = () => {
    const text = draft;
    keptDraft.set(() => "");
    void ask(text);
  };

  return (
    <Box
      ref={content}
      sx={{ display: "flex", flexDirection: "column", minWidth: 0, minHeight: MIN_HEIGHT, maxWidth: 820 }}
    >
      {onList && (
        <Box
          sx={{
            position: "sticky",
            top: 0,
            zIndex: 2,
            display: "flex",
            alignItems: "center",
            gap: 1,
            bgcolor: "background.default",
            mx: { xs: -2, md: -3 },
            px: { xs: 2, md: 3 },
            mt: { xs: -2, md: -3 },
            py: 1,
            mb: 1,
          }}
        >
          <IconButton edge="start" aria-label="Gespräche" title="Gespräche" onClick={onList} sx={{ width: 44, height: 44 }}>
            <ForumOutlinedIcon />
          </IconButton>
          <Typography noWrap color="text.secondary" sx={{ flex: 1, minWidth: 0 }}>
            {thread?.title}
          </Typography>
          {!empty && (
            <Button startIcon={<AddIcon />} onClick={onNew} sx={{ minHeight: 44, flexShrink: 0 }}>
              Neues Gespräch
            </Button>
          )}
        </Box>
      )}

      {conversation.loading && <LoadingState />}
      {thread === null && readError && <ErrorState message={readError} onRetry={read} />}
      {empty && !conversation.loading && !readError && available && <StarterQuestions onAsk={ask} />}

      {turns.map((turn, index) => {
        const last = index === turns.length - 1 && asked === null;
        const running = turn.id === runningTurn;
        return (
          <TurnView
            key={turn.id}
            turn={turn}
            live={
              running
                ? {
                    // Without its stream, only what has been kept of it so far.
                    text: live && live.text.length >= turn.text.length ? live.text : turn.text,
                    activity: readError ? "keine Verbindung, versucht es weiter …" : (live?.activity ?? "denkt nach …"),
                  }
                : undefined
            }
            locked={answering}
            decisions={decisions}
            onApply={apply}
            onDismiss={dismiss}
            onRetry={last && canAsk && !answering ? () => void ask(turn.question) : undefined}
          />
        );
      })}
      {asked !== null && (
        <Box component="article" sx={{ mb: 3 }}>
          <Question text={asked} />
          <Activity text="denkt nach …" />
        </Box>
      )}

      <Composer
        draft={draft}
        onDraft={(text) => keptDraft.set(() => text)}
        onSend={askDraft}
        onStop={conversation.stop}
        answering={answering}
        canStop={runningTurn !== null && !conversation.stopping}
        closed={!canAsk && !(available && answering)}
      >
        {problem && (
          <Box sx={{ mb: 1 }}>
            <ErrorState message={problem} />
          </Box>
        )}
        {status?.available === false && (
          <Typography color="text.secondary" sx={{ mb: 1 }}>
            {status.reason}
          </Typography>
        )}
        {(thread?.long || thread?.closed) && !answering && (
          <Box sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", columnGap: 1, mb: 1 }}>
            <Typography variant="body2" color="text.secondary">
              Dieses Gespräch ist lang. Neues Gespräch beginnen?
            </Typography>
            <Button onClick={onNew} sx={{ minHeight: 44 }}>
              Neues Gespräch
            </Button>
          </Box>
        )}
      </Composer>
    </Box>
  );
};

/** A chat with Claude about stock, week plan, Picnic and cats. It only reads; what
 *  it suggests comes as a card, and happens when somebody taps that. */
const AssistantPage = () => {
  const theme = useTheme();
  const beside = useMediaQuery(theme.breakpoints.up("lg"), { noSsr: true });
  const { view, id } = opened.use();
  const [listOpen, setListOpen] = useState(false);
  const confirm = useConfirm();
  const { notify } = useNotification();
  const status = useRead(getAssistantStatus);
  const threads = useRead<ThreadSummary[]>(listThreads);
  const { load: loadStatus } = status;
  const { load: loadThreads } = threads;
  useRegisterRefresh(useCallback(() => Promise.all([loadStatus(), loadThreads()]), [loadStatus, loadThreads]));

  const open = (next: number | null) => {
    setListOpen(false);
    show(next);
    void loadThreads();
  };

  const remove = async (gone: number) => {
    const title = threads.data?.find((thread) => thread.id === gone)?.title;
    const sure = await confirm({
      title: "Gespräch wirklich löschen?",
      text: title && `„${title}“`,
      confirmLabel: "Löschen",
      danger: true,
    });
    if (!sure) return;
    try {
      await withLimit(deleteThread(gone), OWN_LIMIT_MS, noAnswer());
      if (opened.get().id === gone) show(null);
    } catch (e) {
      if (!(isRefusal(e) && (e as ReasonedError).status === 404)) {
        notify(errorText(e, "Das Gespräch ließ sich nicht löschen."), "error");
      }
    }
    await loadThreads();
  };

  return (
    <PageBody>
      {status.data === null && status.failed && (
        <Box sx={{ mb: 2 }}>
          <ErrorState message="Der Assistent ließ sich nicht laden." onRetry={loadStatus} />
        </Box>
      )}
      <Box sx={{ display: "grid", gridTemplateColumns: { xs: "minmax(0, 1fr)", lg: "280px minmax(0, 1fr)" }, columnGap: 5 }}>
        <ThreadDrawer
          beside={beside}
          open={listOpen}
          onClose={() => setListOpen(false)}
          threads={threads.data}
          failed={threads.failed}
          onRetry={loadThreads}
          current={id}
          onPick={open}
          onNew={() => open(null)}
          onDelete={remove}
        />
        <Conversation
          key={view}
          view={view}
          firstId={id}
          status={status.data}
          onChanged={loadThreads}
          onNew={() => open(null)}
          onList={
            beside
              ? undefined
              : () => {
                  setListOpen(true);
                  void loadThreads();
                }
          }
        />
      </Box>
    </PageBody>
  );
};

export default AssistantPage;
