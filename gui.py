"""Folder picker and local report export for the DAW work estimator."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from itertools import count
from pathlib import Path
import subprocess
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from analyze import duration, markdown
from estimator import MixedProjectError, analyze


def analyze_and_save(folder, daw=None):
    root = Path(folder).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(f'Choose a project folder: {root}')

    report = analyze(root, daw=daw)
    summary = markdown(report, None)
    for number in count(1):
        suffix = '' if number == 1 else f' ({number})'
        path = root / f"{report['daw']} Work Hours Analysis{suffix}.md"
        try:
            output = path.open('x', encoding='utf-8')
        except FileExistsError:
            continue
        try:
            with output:
                output.write(summary)
        except OSError:
            with suppress(OSError):
                path.unlink()
            raise
        return path, report['estimate']


class EstimatorWindow:
    def __init__(self, root, executor):
        self.root = root
        self.executor = executor
        self.job = None
        self.report_path = None

        root.title('Project Work Estimator')
        root.geometry('700x300')
        root.minsize(560, 300)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)

        panel = ttk.Frame(root, padding=(24, 20))
        panel.grid(sticky='nsew')
        panel.columnconfigure(0, weight=1)
        ttk.Label(panel, text='Estimate project work hours', font=('Segoe UI', 19, 'bold')).grid(sticky='w')
        ttk.Label(panel, text='Choose a Pro Tools or Cakewalk project folder. The report will be saved there.').grid(
            row=1, sticky='w', pady=(4, 17)
        )

        ttk.Label(panel, text='Project folder').grid(row=2, sticky='w', pady=(0, 4))
        self.folder = tk.StringVar(master=root)
        self.folder_entry = ttk.Entry(panel, textvariable=self.folder)
        self.folder_entry.grid(row=3, column=0, sticky='ew', ipady=4)
        self.browse_button = ttk.Button(panel, text='Browse…', command=self.browse)
        self.browse_button.grid(row=3, column=1, sticky='ns', padx=(8, 0))

        actions = ttk.Frame(panel)
        actions.grid(row=4, columnspan=2, sticky='ew', pady=(14, 5))
        self.analyze_button = ttk.Button(actions, text='Analyze', command=self.start)
        self.analyze_button.pack(side='left', ipady=3)
        self.open_button = ttk.Button(actions, text='Open report', command=self.open_report, state='disabled')
        self.open_button.pack(side='left', padx=8, ipady=3)
        self.progress = ttk.Progressbar(actions, mode='indeterminate', length=110)

        self.status = tk.StringVar(master=root)
        status_label = ttk.Label(panel, textvariable=self.status, wraplength=500, justify='left')
        status_label.grid(row=5, columnspan=2, sticky='ew', pady=(5, 0))
        panel.bind('<Configure>', lambda event: status_label.configure(wraplength=max(1, event.width - 48)))
        self.folder.trace_add('write', self.folder_changed)
        self.folder_changed()
        self.folder_entry.bind('<Return>', lambda _event: self.start())
        self.folder_entry.focus_set()

    def folder_changed(self, *_args):
        self.report_path = None
        self.open_button.state(['disabled'])
        if self.job is None:
            self.status.set('')
            self.analyze_button.state(['!disabled'] if self.folder.get().strip() else ['disabled'])

    def browse(self):
        folder = filedialog.askdirectory(parent=self.root, title='Choose a project folder', mustexist=True)
        if folder:
            self.folder.set(folder)

    def start(self, daw=None):
        folder = self.folder.get().strip().strip('"')
        if self.job is not None or not folder:
            return
        self.report_path = None
        for widget in (self.folder_entry, self.browse_button, self.analyze_button, self.open_button):
            widget.state(['disabled'])
        self.status.set('Analyzing project files…')
        self.progress.pack(side='left', padx=(5, 0))
        self.progress.start(15)
        self.job = self.executor.submit(analyze_and_save, folder, daw)
        self.root.after(75, self.check_result)

    def check_result(self):
        if not self.job.done():
            self.root.after(75, self.check_result)
            return

        job, self.job = self.job, None
        self.progress.stop()
        self.progress.pack_forget()
        for widget in (self.folder_entry, self.browse_button, self.analyze_button):
            widget.state(['!disabled'])
        try:
            self.report_path, estimate = job.result()
        except MixedProjectError:
            cakewalk = messagebox.askyesnocancel(
                'Choose project type',
                'This folder contains Cakewalk and Pro Tools projects.\n\n'
                'Choose Yes for Cakewalk or No for Pro Tools.', parent=self.root,
            )
            if cakewalk is None:
                self.status.set('Analysis canceled.')
            else:
                self.start('Cakewalk' if cakewalk else 'Pro Tools')
            return
        except Exception as error:
            self.status.set(f'Could not analyze or save the report.\n{error}')
            return

        self.open_button.state(['!disabled'])
        total = estimate['total_seconds']
        if total is None:
            result = 'Insufficient evidence to estimate work hours.'
        else:
            sessions = len(estimate['sessions'])
            label = 'session' if sessions == 1 else 'sessions'
            result = f'Estimated time {duration(total)} across {sessions} {label}.'
        self.status.set(f'{result}\nSaved {self.report_path.name}')

    def open_report(self):
        if self.report_path is None:
            return
        try:
            subprocess.Popen(['notepad.exe', str(self.report_path)])
        except OSError as error:
            self.status.set(f'Could not open the report.\n{error}')


def main():
    root = tk.Tk()
    with ThreadPoolExecutor(max_workers=1) as executor:
        EstimatorWindow(root, executor)
        root.mainloop()


if __name__ == '__main__':
    main()
