import { createContext, useContext } from 'react'

type NoticeModalContextValue = {
  openNoticeModal: () => void
}

const NoticeModalContext = createContext<NoticeModalContextValue | null>(null)

// eslint-disable-next-line react-refresh/only-export-components
export function useNoticeModal(): NoticeModalContextValue | null {
  return useContext(NoticeModalContext)
}

export const NoticeModalProvider = NoticeModalContext.Provider
